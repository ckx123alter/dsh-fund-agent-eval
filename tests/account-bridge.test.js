import assert from 'node:assert/strict'
import test from 'node:test'
import { startAccountBridge } from '../account-bridge.js'

test('the account bridge uses only the signed-in account and stops on quota errors', async t => {
  let signedIn = false
  let failureCode
  let calls = 0
  const llm = {
    listProviders: () => [{ id: 'deepseek-account' }, { id: 'deepseek-official' }],
    listModels: async provider => {
      assert.equal(provider, 'deepseek-account')
      return [{ id: 'deepseek-v4.1-flash' }]
    },
    async *stream({ provider, model, messages, system }) {
      calls++
      assert.equal(provider, 'deepseek-account')
      assert.equal(model, 'deepseek-v4.1-flash')
      assert.equal(system, 'rubric')
      assert.equal(messages[0].content[0].text, 'evidence')
      if (failureCode) {
        yield { type: 'finish', reason: { kind: 'error', failure: { code: failureCode } } }
        return
      }
      yield { type: 'reasoning-delta', text: 'private reasoning' }
      yield { type: 'text-delta', text: '{"score":1}' }
      yield { type: 'finish', reason: { kind: 'stop' } }
    },
  }
  const services = { llm, deepseekAccount: { getState: async () => ({ status: signedIn ? 'credential-stored' : 'signed-out' }) } }
  const bridge = await startAccountBridge({ get: key => services[key] })
  t.after(() => bridge.close())
  const base = bridge.env.FUND_EVAL_BRIDGE_URL
  const headers = { Authorization: 'Bearer ' + bridge.env.FUND_EVAL_BRIDGE_TOKEN }
  assert.equal((await fetch(base + '/models')).status, 403)
  assert.equal((await fetch(base + '/models', { headers })).status, 401)
  assert.equal(calls, 0)
  signedIn = true
  assert.deepEqual(await (await fetch(base + '/models', { headers })).json(), { models: ['deepseek-v4.1-flash'] })
  const body = JSON.stringify({ model: 'deepseek-v4.1-flash', messages: [
    { role: 'system', content: 'rubric' }, { role: 'user', content: 'evidence' },
  ] })
  const judge = () => fetch(base + '/judge', { method: 'POST', headers, body })
  const reply = await (await judge()).json()
  assert.equal(reply.choices[0].message.content, '{"score":1}')
  failureCode = 'ACCOUNT_QUOTA'
  const rejected = await judge()
  assert.equal(rejected.status, 402)
  assert.match((await rejected.json()).detail, /额度不足/)
  assert.equal(calls, 2)
  for (const [code, status] of [['RATE_LIMIT', 429], ['TIMEOUT', 504], ['SERVER', 502],
    ['CONTEXT_WINDOW_EXCEEDED', 413], ['CONTENT_REFUSED', 400], ['ACCOUNT_TOKEN_INVALID', 401]]) {
    failureCode = code
    assert.equal((await judge()).status, status, code)
  }
})
