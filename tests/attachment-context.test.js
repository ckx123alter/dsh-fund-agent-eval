import assert from 'node:assert/strict'
import test from 'node:test'
import { resolve } from 'node:path'
import { attachmentWaitState, selectAttachment, userMessages } from '../attachment-context.js'

const file = (char, name) => ({ type: 'file', attachment: { attachmentId: 'sha256:' + char.repeat(64), name, bytes: 12 } })
const user = (id, ...content) => ({ id, role: 'user', source: { kind: 'user' }, content })
const words = text => ({ type: 'text', text })
function sessionWith(messages) {
  return {
    header: {}, get seq() { return messages.length },
    get surface() { return { nodes: messages.map((_, seq) => seq) } },
    eventAt: seq => ({ type: 'user/message', data: messages[seq] }),
  }
}

test('a current upload wins, duplicate filenames require a choice, and only human files qualify', () => {
  const first = file('a', 'trace.jsonl'), second = file('b', 'trace.jsonl')
  const history = [user('1', first), { ...user('2', second), source: { kind: 'runtime-context' } }, user('3')]
  const messages = userMessages(sessionWith(history))
  assert.equal(selectAttachment(messages, undefined, true).ref, first.attachment)
  messages.push(user('4', second))
  assert.equal(selectAttachment(messages, undefined, true).ref, second.attachment)
  messages.push(user('5'))
  assert.equal(selectAttachment(messages, 'trace.jsonl', true).status, 'choose_attachment')
  assert.equal(selectAttachment(messages, second.attachment.attachmentId, true).ref, second.attachment)
  messages.push(user('6', file('c', 'readme.txt')))
  assert.equal(selectAttachment(messages, undefined, true).status, 'awaiting_attachment')
})

test('an upload reminder is session-local and expires when the conversation moves on', () => {
  const messages = [user('first')]
  const session = sessionWith(messages)
  const waiting = attachmentWaitState()
  waiting.remember(session, 'first')
  assert.match(waiting.hint(session), /fund_eval_start/)
  assert.equal(waiting.hint(sessionWith(messages)), '')
  messages.push(user('second'))
  assert.equal(waiting.hint(session), '')
  waiting.remember(session, 'second')
  waiting.clear(session)
  assert.equal(waiting.hint(session), '')
})

test('relative references use the directory when sent, including after a directory change', () => {
  const ref = words('评测 @"样例 文件.jsonl"')
  const events = [
    { type: 'user/message', data: user('old', ref) },
    { type: 'working-directory/change', data: { cwd: resolve('other') } },
    { type: 'user/message', data: user('new', ref) },
    { type: 'user/message', data: user('ask') },
  ]
  const session = { header: { cwd: resolve('original') }, seq: events.length, eventAt: i => events[i],
    surface: { nodes: [0, 2, 3] } }
  const messages = userMessages(session)
  const choice = selectAttachment(messages, undefined, true)
  assert.equal(choice.status, 'choose_attachment')
  assert.deepEqual(choice.files.map(f => f.id), [resolve('original', '样例 文件.jsonl'), resolve('other', '样例 文件.jsonl')].map(p => '@' + p))
  assert.equal(selectAttachment(messages, choice.files[0].id, true).ref.cwd, resolve('original'))
  session.surface.nodes = [2, 3]
  assert.equal(selectAttachment(userMessages(session), undefined, true).ref.cwd, resolve('other'))
})

test('only explicit mentions qualify and mixed sources require a choice', () => {
  const messages = [user('one', words('trace.jsonl a@fake.jsonl @folder/')), user('two', words('请评测 @a.jsonl，'), file('c', 'b.jsonl'))]
  assert.equal(selectAttachment(messages.slice(0, 1), undefined, true).status, 'awaiting_attachment')
  assert.equal(selectAttachment(messages, 'unmentioned.jsonl', true).status, 'awaiting_attachment')
  assert.deepEqual(selectAttachment(messages, undefined, true).files.map(f => f.name), ['a.jsonl', 'b.jsonl'])
  assert.equal(selectAttachment(messages, '@a.jsonl', true).ref.path, 'a.jsonl')
  assert.equal(selectAttachment([...messages, user('followup')], undefined, false).ref, undefined)
})
