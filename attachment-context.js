function messageFiles(message) {
  return message.content.filter(part => part.type === 'file').map(part => part.attachment)
}

export function userMessages(session) {
  return session.deriveMessages().filter(m => m.role === 'user' && m.source.kind === 'user')
}

export function selectAttachment(messages, selector, required) {
  const latest = messageFiles(messages.at(-1))
  if (!required && !selector && !latest.length) return {}
  const candidates = selector || !latest.length ? messages.flatMap(messageFiles) : latest
  const files = candidates.filter(ref => /\.jsonl$/i.test(ref.name) && /^sha256:[0-9a-f]{64}$/.test(ref.attachmentId))
  const matches = selector ? files.filter(ref => ref.name === selector || ref.attachmentId === selector) : files
  const unique = [...new Map(matches.map(ref => [ref.attachmentId, ref])).values()]
  if (unique.length === 1) return { ref: unique[0] }
  if (!unique.length) return { status: 'awaiting_attachment', message: selector ? '当前会话没有找到指定的 JSONL 附件，请核对文件名或重新上传。' : '请上传要评测的 .jsonl 轨迹文件。收到后可继续本次请求。' }
  return { status: 'choose_attachment', message: '有多份轨迹，请让用户选择一份。', files: unique.map(ref => ({ name: ref.name, id: ref.attachmentId })) }
}

export function attachmentWaitState() {
  const pending = new WeakMap()
  return {
    remember(session, messageId) { pending.set(session, messageId) },
    clear(session) { pending.delete(session) },
    hint(session) {
      const id = pending.get(session)
      if (!id) return ''
      const messages = userMessages(session)
      if (messages.at(-1)?.id !== id) {
        pending.delete(session)
        return ''
      }
      return '上次发起基金轨迹评测时缺少附件。如果这条新消息是在补传 JSONL，继续调用 fund_eval_start；有多个候选让用户选择。用户取消、换话题或仅查询时按新请求处理。'
    },
  }
}
