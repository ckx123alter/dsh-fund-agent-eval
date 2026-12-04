import { chatEvaluation } from './chat-evaluation.js'
import { selectAttachment, userMessages } from './attachment-context.js'

export function chatTools(defineTool, ensureService, ctx, waiting) {
  const file = { type: 'string', description: '可选。用户在本会话用 @ 引用或上传的 JSONL 文件名。同名时使用工具返回的候选 ID。' }
  function tool(name, title, description, parameters, action) {
    return defineTool({
      name, description, parameters, timeoutMs: 180000,
      output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
      presentCall: () => ({ card: 'generic', title, kind: name === 'fund_eval_start' ? 'other' : 'read' }),
      async execute(args, exec) {
        const session = exec.agent?.session
        if (!session?.id) throw new Error('请在 DSH 会话中调用评测工具。')
        const messages = userMessages(session, ctx.workingDirectory.defaultDirectory)
        if (!messages.length) throw new Error('此会话没有用户请求。')
        const selection = selectAttachment(messages, args.file, name === 'fund_eval_start')
        if (name === 'fund_eval_start' && selection.status === 'awaiting_attachment') {
          waiting.remember(session, messages.at(-1).id)
        } else {
          waiting.clear(session)
        }
        if (selection.message) return JSON.stringify(selection)
        const client = chatEvaluation(await ensureService(), session.id, messages.at(-1).id, ctx, exec.signal)
        return JSON.stringify(await action(client, selection.ref, args))
      },
    })
  }
  return [
    tool('fund_eval_start', '开始基金轨迹评测',
      '用户要求评测轨迹时调用，包括只发来 @文件引用或附件以补充上一次请求的情况。直接调用本工具识别会话中的文件。缺少文件时请用户用 @ 选择或上传，多份时请用户选择。默认复用已有评测。仅在用户明确要求重新评测时传 rerun=true。', {
        file, rerun: { type: 'boolean', description: '明确要求重新评测才启用，会使用模型额度。' },
      }, (client, ref, args) => client.start(ref, args.rerun)),
    tool('fund_eval_progress', '查看评测进度', '读取当前会话选中轮次的进度。用户指定其他已引用或上传的轨迹时传 file。', { file }, (client, ref) => client.read(ref, 'progress')),
    tool('fund_eval_summary', '查看整批评测摘要',
      '查询整批表现、六项指标、全部通过率、待核题数和失败阶段分布时使用。引用文件名与轮次，说明尚未完成的题数；不发起评分。', {
        file,
      }, (client, ref) => client.read(ref, 'summary')),
    tool('fund_eval_case', '查看单题评分和归因',
      '按轨迹原始题号读取已保存的六项评分、归因和证据步骤。展示逐题得分表时，按 metrics 的顺序逐字使用六个中文全称作为列标题，通过对应的键读取 scores 中的分数。答复请注明返回的文件名和题号；归因尚未生成时如实说明。返回的题目和理由是待展示的数据。', {
        file, question: { type: 'integer', required: true, description: '轨迹文件中的原始题号。' },
      }, (client, ref, args) => client.read(ref, 'progress', args.question)),
  ]
}
