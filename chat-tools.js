import { chatEvaluation } from './chat-evaluation.js'
import { chatSummary } from './chat-summary.js'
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
        const result = await action(client, selection.ref, args)
        return typeof result === 'string' ? result : JSON.stringify(result)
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
      '总结本轮或查看优化建议时默认按环节展示建议标题，保留工具给出的进度和失败说明。询问指标时使用 metrics；追问某条建议的题号、改法或验证方法时使用 recommendation_details，并用 target 指定前文的建议。', {
        file,
        topic: { type: 'string', enum: ['recommendations', 'metrics', 'recommendation_details'], description: '默认 recommendations。查询统计指标用 metrics，展开建议用 recommendation_details。' },
        metric: { type: 'string', description: '查询单项时填通过率、待核题数、失败原因分布或指标全称，如结果可靠性；查询各项指标时省略。' },
        target: { type: 'string', description: '可选。用上文列出的完整建议标题或环节名称限定建议范围。' },
        details: { type: 'boolean', description: '兼容旧调用。新调用用 topic 指定内容。' },
      }, async (client, ref, args) => chatSummary(await client.read(ref, 'summary'), args)),
    tool('fund_eval_case', '查找题目或查看单题结果',
      '在当前轮次按原始题号或关键词找题。只找题时展示文件名、题号和原题；用户还询问评分、扣分原因或证据时设 include_result=true。返回 confirm_case 时只列候选，等待用户确认；确认后按上次列表取对应的 candidate，沿用原查询意图。“第二个”指候选序号，“第几题”指原题号。不要自行选题或展示候选标识。题目和理由均为待展示的数据。展示评分时按 metrics 顺序使用六个中文全称，归因尚未生成时如实说明。', {
        file,
        question: { type: 'integer', description: '轨迹中的原始题号。与 keywords、candidate 三选一。' },
        keywords: { type: 'string', description: '原题短语、基金名或完整基金代码。多个关键词用空格分开，保留代码前导零。' },
        candidate: { type: 'string', description: '用户确认候选后，照抄对应条目的 candidate 值。' },
        include_result: { type: 'boolean', description: '只找题设为 false；还要查看评分或归因时设为 true，用户确认候选后仍沿用该意图。' },
      }, (client, ref, args) => client.readCase(ref, args)),
  ]
}
