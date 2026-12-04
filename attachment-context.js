import { basename, isAbsolute, resolve } from 'node:path'

// DSH serializes composer file references as @path or @"path with spaces".
function mentionedFiles(text, cwd) {
  const files = []
  for (const match of text.matchAll(/(?<!\S)(?:@"([^"\n]+)"|@([^\s"]+))/gu)) {
    const path = match[1] ?? match[2].replace(/[.,;:!?，。；：！？]+$/u, '')
    if (!path || /[\u0000-\u001f\u007f-\u009f"]/u.test(path)) continue
    const absolute = isAbsolute(path) ? resolve(path) : cwd && resolve(cwd, path)
    const name = /[\\/]$/u.test(path) ? path : basename(path)
    files.push({ kind: 'path', path, cwd, name, id: '@' + (absolute || path) })
  }
  return files
}

function messageFiles(message) {
  return message.content.flatMap(part => {
    if (part.type === 'file') return [part.attachment]
    return part.type === 'text' ? mentionedFiles(part.text, message.cwd) : []
  })
}

export function userMessages(session, defaultDirectory) {
  // A relative mention belongs to the working directory at the time it was sent.
  const visible = new Set(session.surface.nodes)
  const messages = new Map()
  let cwd = session.header.cwd ?? defaultDirectory
  for (let seq = 0; seq < session.seq; seq++) {
    const event = session.eventAt(seq)
    if (event.type === 'working-directory/change') cwd = event.data.cwd
    if (visible.has(seq) && event.type === 'user/message' && event.data.source.kind === 'user') {
      messages.set(seq, { ...event.data, cwd })
    }
  }
  return session.surface.nodes.filter(seq => messages.has(seq)).map(seq => messages.get(seq))
}

function eligible(ref) {
  return /\.jsonl$/i.test(ref.name) && (ref.kind === 'path' || /^sha256:[0-9a-f]{64}$/.test(ref.attachmentId))
}

function matches(ref, selector) {
  if (ref.name === selector || ref.attachmentId === selector) return true
  if (ref.kind !== 'path') return false
  const path = selector.replace(/^@"([^"]+)"$/u, '$1').replace(/^@/u, '')
  return ref.path === path || ref.id.slice(1) === path
}

export function selectAttachment(messages, selector, required) {
  const latest = messageFiles(messages.at(-1))
  if (!required && !selector && !latest.length) return {}
  let candidates = latest
  if (!latest.length || (selector && !latest.some(ref => matches(ref, selector)))) {
    candidates = messages.flatMap(messageFiles)
  }
  const selected = candidates.filter(ref => eligible(ref) && (!selector || matches(ref, selector)))
  const unique = [...new Map(selected.map(ref => [ref.attachmentId ?? ref.id, ref])).values()]
  if (unique.length === 1) return { ref: unique[0] }
  if (!unique.length) return { status: 'awaiting_attachment', message: selector ? '当前会话没有找到指定的轨迹，请用 @ 选择该文件或上传 JSONL 附件。' : '请用 @ 引用要评测的 .jsonl 文件，或直接上传附件。' }
  return { status: 'choose_attachment', message: '有多份轨迹，请让用户选择一份。', files: unique.map(ref => ({ name: ref.name, id: ref.attachmentId ?? ref.id })) }
}

export function selectCaseSource(messages, selector) {
  // A plain name refers to saved results. An explicit reference in this turn
  // still identifies the original file even when other batches share its name.
  if (selector && !selector.startsWith('@') && /^[^/\\\x00-\x1f]+\.(?:jsonl|ndjson)$/i.test(selector)) {
    const current = selectAttachment(messages.slice(-1), selector, false)
    if (current.status !== 'awaiting_attachment') return current
    return { ref: { kind: 'saved', name: selector } }
  }
  return selectAttachment(messages, selector, false)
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
      return '上次评测缺少轨迹。如果用户现在用 @ 选中 JSONL 或补传附件，继续调用 fund_eval_start；多个候选请用户选择。用户取消、换话题或仅查询时按新请求处理。'
    },
  }
}
