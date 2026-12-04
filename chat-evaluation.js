import { createHash } from 'node:crypto'
import { prepareTraceSource } from './trace-source.js'

const hash = value => createHash('sha256').update(value).digest('hex')

// Keys identify user-selected references within one conversation. Source contents are
// checked for start/rerun; historical reads use the batch bound to that reference.
export function chatEvaluation(service, sessionId, messageId, ctx, signal) {
  const session = hash(sessionId)
  async function request(path, options = {}) {
    const response = await fetch(service.base + '/api/chat/' + path, {
      ...options, signal, redirect: 'error',
      headers: { ...options.headers, Authorization: 'Bearer ' + service.hostKey },
    })
    const body = await response.json()
    if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : '本地评测请求失败。')
    return body
  }

  async function start(ref, rerun = false) {
    const source = await prepareTraceSource(ref, ctx, signal)
    const { digest } = source
    const requestId = hash(JSON.stringify([session, messageId, digest, rerun]))
    const begin = () => request(session + '/start', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ digest, request_id: requestId, rerun, path_key: pathKey(ref) }),
    })
    const selected = await begin()
    if (!selected.needs_upload) return selected
    const form = new FormData()
    form.append('file', await source.openBlob(), source.name)
    await request('files/' + digest, { method: 'PUT', body: form })
    const result = await begin()
    if (result.needs_upload) throw new Error('导入的批次已被删除，请重新评测。')
    return result
  }

  async function readSelected(ref, endpoint, query) {
    if (ref?.kind === 'saved') query.set('filename', ref.name)
    else if (ref?.kind === 'path') query.set('path_key', pathKey(ref))
    else if (ref) query.set('digest', ref.attachmentId.slice(7))
    const lookup = () => request(session + '/' + endpoint + '?' + query)
    const result = await lookup()
    if (!result.needs_digest) return result
    // Older imports and files first seen through the panel have no path binding yet.
    const source = await prepareTraceSource(ref, ctx, signal)
    query.set('digest', source.digest)
    return lookup()
  }
  function read(ref, view, question) {
    const query = new URLSearchParams({ view })
    if (question !== undefined) query.set('question', question)
    return readSelected(ref, 'result', query)
  }

  function readCase(ref, { question, keywords, candidate, include_result, run_choice }) {
    const query = new URLSearchParams()
    if (include_result !== undefined) query.set('include_result', include_result)
    if (question !== undefined) query.set('question', question)
    if (keywords !== undefined) query.set('keywords', keywords)
    if (candidate !== undefined) query.set('candidate', candidate)
    if (run_choice !== undefined) query.set('run_choice', run_choice)
    return readSelected(ref, 'case', query)
  }
  return { start, read, readCase }
}

function pathKey(ref) {
  return ref.kind === 'path' ? hash(ref.id) : undefined
}
