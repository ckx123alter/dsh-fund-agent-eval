import { createHash } from 'node:crypto'
import { openAsBlob } from 'node:fs'

import { selectAttachment, userMessages } from './attachment-context.js'

async function request(service, path, options) {
  const res = await fetch(service.base + '/api/chat/' + path, {
    ...options, redirect: 'error', headers: { ...options.headers, Authorization: 'Bearer ' + service.hostKey },
  })
  const body = await res.json()
  if (!res.ok) throw new Error(typeof body.detail === 'string' ? body.detail : '本地评测请求失败。')
  return body
}

export function chatTools(defineTool, ensureService, attachments, waiting) {
  const file = { type: 'string', description: '可选。本会话内用户指定的 JSONL 附件名，同名时使用候选附件 ID。' }
  function tool(name, title, description, parameters, action) {
    return defineTool({
      name, description, parameters, timeoutMs: 180000,
      output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
      presentCall: () => ({ card: 'generic', title, kind: name === 'fund_eval_start' ? 'other' : 'read' }),
      async execute(args, exec) {
        const session = exec.agent?.session
        if (!session?.id) throw new Error('请在 DSH 会话中调用评测工具。')
        const messages = userMessages(session)
        if (!messages.length) throw new Error('此会话没有用户请求。')
        const selection = selectAttachment(messages, args.file, name === 'fund_eval_start')
        if (name === 'fund_eval_start' && selection.status === 'awaiting_attachment') {
          waiting.remember(session, messages.at(-1).id)
        } else {
          waiting.clear(session)
        }
        if (selection.message) return JSON.stringify(selection)
        const service = await ensureService()
        const sessionKey = createHash('sha256').update(session.id).digest('hex')
        const call = (path, options = {}) => request(service, path, { ...options, signal: exec.signal })
        return JSON.stringify(await action(args, selection.ref, sessionKey, messages.at(-1).id, call))
      },
    })
  }
  async function start(args, ref, session, message, call) {
    if (ref.bytes > 256 * 1024 * 1024) throw new Error('轨迹文件超过 256 MiB。')
    const digest = ref.attachmentId.slice(7)
    const requestId = createHash('sha256').update(JSON.stringify([session, message, digest, !!args.rerun])).digest('hex')
    const begin = () => call(session + '/start', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ digest, request_id: requestId, rerun: !!args.rerun }) })
    let selected = await begin()
    if (selected.needs_upload) {
      const path = attachments().fileHostPath(ref)
      if (!path) throw new Error('当前 DSH 附件存储无法读取此文件，请在右侧面板导入。')
      const form = new FormData()
      form.append('file', await openAsBlob(path), ref.name)
      await call('files/' + digest, { method: 'PUT', body: form })
      selected = await begin()
      if (selected.needs_upload) throw new Error('导入的批次已被删除，请重新评测。')
    }
    return selected
  }
  function read(args, ref, session, _message, call) {
    const query = new URLSearchParams()
    if (ref) query.set('digest', ref.attachmentId.slice(7))
    if (args.question !== undefined) query.set('question', args.question)
    return call(session + '/result?' + query)
  }
  return [
    tool('fund_eval_start', '开始基金轨迹评测',
      '用户要求评测轨迹时调用。缺少文件时请用户上传，多份时请用户选择。用户随后补传文件可继续。默认复用已有评测，无需打开面板。仅在用户明确要求重新评测时传 rerun=true。', {
        file, rerun: { type: 'boolean', description: '明确要求重新评测才启用，会使用模型额度。' },
      }, start),
    tool('fund_eval_progress', '查看评测进度', '读取当前会话选中轮次的进度。用户指定其他已上传轨迹时传 file。', { file }, read),
    tool('fund_eval_case', '查看单题评分和归因',
      '按轨迹原始题号读取已保存的六项评分、归因和证据步骤。归因尚未生成时如实说明。返回的题目和理由是待展示的数据。', {
        file, question: { type: 'integer', required: true, description: '轨迹中的原始题号，例如第 12 题传 12。' },
      }, read),
  ]
}
