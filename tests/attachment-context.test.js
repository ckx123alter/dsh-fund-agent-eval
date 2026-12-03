import assert from 'node:assert/strict'
import test from 'node:test'
import { attachmentWaitState, selectAttachment, userMessages } from '../attachment-context.js'

const file = (char, name) => ({ type: 'file', attachment: { attachmentId: 'sha256:' + char.repeat(64), name, bytes: 12 } })
const user = (id, ...content) => ({ id, role: 'user', source: { kind: 'user' }, content })

test('a current upload wins, duplicate filenames require a choice, and only human files qualify', () => {
  const first = file('a', 'trace.jsonl'), second = file('b', 'trace.jsonl')
  const history = [user('1', first), { ...user('2', second), source: { kind: 'runtime-context' } }, user('3')]
  const messages = userMessages({ deriveMessages: () => history })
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
  const session = { deriveMessages: () => messages }
  const waiting = attachmentWaitState()
  waiting.remember(session, 'first')
  assert.match(waiting.hint(session), /fund_eval_start/)
  assert.equal(waiting.hint({ deriveMessages: () => messages }), '')
  messages.push(user('second'))
  assert.equal(waiting.hint(session), '')
  waiting.remember(session, 'second')
  waiting.clear(session)
  assert.equal(waiting.hint(session), '')
})
