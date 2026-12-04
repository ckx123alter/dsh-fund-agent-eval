import { createServer } from 'node:http'
import { randomBytes } from 'node:crypto'

const provider = 'deepseek-account'
const flashModels = ['deepseek-flash', 'deepseek-v4.1-flash', 'deepseek-v4-flash']

function accountError(code) {
  if (['ACCOUNT_SIGN_IN_REQUIRED', 'ACCOUNT_TOKEN_INVALID', 'AUTH', 'HTTP_401', 'MISSING_CREDENTIAL'].includes(code))
    return [401, '请先在 DSH 桌面端登录 DeepSeek 账户，再开始评测。']
  if (['ACCOUNT_QUOTA_EXCEEDED', 'ACCOUNT_QUOTA', 'QUOTA', 'HTTP_402'].includes(code))
    return [402, 'DSH 账户额度不足，请在 DSH 查看账户余额后重试。']
  if (['RATE_LIMIT', 'HTTP_429'].includes(code)) return [429, 'DSH 账户请求过于频繁，请稍后重试。']
  if (code === 'TIMEOUT') return [504, 'DSH 账户模型响应超时，请稍后重试。']
  if (code === 'CONTEXT_WINDOW_EXCEEDED') return [413, '本题评测证据超过当前 DSH 模型的上下文长度。']
  if (code === 'CONTENT_REFUSED') return [400, 'DSH 模型拒绝处理本题评测内容。']
  if (['MODEL_UNSUPPORTED', 'CLIENT_UPGRADE_REQUIRED', 'UNKNOWN_MODEL'].includes(code))
    return [409, '当前 DSH 账户无法使用所需的 Flash 模型，请检查账户模型列表或更新 DSH。']
  if (code === 'NO_ADAPTER') return [409, '请在 DSH 启用 DeepSeek 账户模型服务。']
  if (code === 'STREAM_CLOSED') return [422, 'DSH 模型输出流提前关闭。']
  if (code === 'EMPTY_RESPONSE') return [422, 'DSH 模型未返回文本结果。']
  if (['SERVER', 'TRANSPORT', 'MALFORMED_RESPONSE'].includes(code))
    return [502, 'DSH 账户模型服务暂时不可用，请稍后重试。']
  return [400, 'DSH 账户模型调用失败，请检查 DSH 模型设置后重试。']
}

export async function startAccountBridge(ctx) {
  const token = randomBytes(32).toString('hex')
  const lifetime = new AbortController()
  const server = createServer(async (req, res) => {
    const send = (status, value) => {
      if (res.destroyed) return
      res.writeHead(status, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' })
      res.end(JSON.stringify(value))
    }
    if (req.headers.authorization !== 'Bearer ' + token) return send(403, {})
    const disconnect = new AbortController()
    res.on('close', () => disconnect.abort())
    const signal = AbortSignal.any([lifetime.signal, disconnect.signal, AbortSignal.timeout(240000)])
    try {
      const llm = ctx.get('llm')
      const account = ctx.get('deepseekAccount')
      if (!llm || !account || !llm.listProviders().some(route => route.id === provider))
        return send(409, { detail: accountError('NO_ADAPTER')[1] })
      if ((await account.getState()).status !== 'credential-stored')
        return send(401, { detail: accountError('ACCOUNT_SIGN_IN_REQUIRED')[1] })
      if (req.method === 'GET' && req.url === '/models') {
        const catalog = await llm.listModels(provider)
        const models = flashModels.filter(id => catalog.some(model => model.id === id))
        if (!models.length) return send(409, { detail: accountError('MODEL_UNSUPPORTED')[1] })
        return send(200, { models })
      }
      if (req.method !== 'POST' || req.url !== '/judge') return send(404, {})
      const parts = []
      let size = 0
      for await (const chunk of req) {
        size += chunk.length
        if (size > 64 * 1024 * 1024) return send(413, { detail: '单次评分证据超过大小限制。' })
        parts.push(chunk)
      }
      const { messages, model } = JSON.parse(Buffer.concat(parts).toString('utf8'))
      const [rubric, evidence] = messages
      if (!flashModels.includes(model) || messages.length !== 2 || rubric.role !== 'system' ||
          evidence.role !== 'user' || typeof rubric.content !== 'string' || typeof evidence.content !== 'string')
        return send(400, { detail: '评分请求格式不正确。' })
      let text = ''
      let finishReason
      for await (const chunk of llm.stream({
        provider, model, system: rubric.content, temperature: 0, signal,
        messages: [{ role: 'user', content: [{ type: 'text', text: evidence.content }] }],
      })) {
        if (chunk.type === 'text-delta') text += chunk.text
        if (chunk.type === 'finish') {
          if (chunk.reason.failure) {
            const [status, detail] = accountError(chunk.reason.failure.code)
            return send(status, { detail })
          }
          finishReason = chunk.reason.kind
        }
      }
      if (finishReason !== 'stop') {
        const detail = finishReason === 'length' ? 'DSH 模型达到输出长度上限，结果被截断。'
          : `DSH 模型未正常结束输出（${finishReason || '缺少结束标记'}）。`
        return send(422, { detail })
      }
      if (!text.trim()) return send(422, { detail: 'DSH 模型未返回文本结果。' })
      send(200, { model, choices: [{ finish_reason: 'stop', message: { content: text } }] })
    } catch (error) {
      const [status, detail] = accountError(error?.code)
      send(status, { detail })
    }
  })
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(0, '127.0.0.1', resolve)
  })
  return {
    env: { FUND_EVAL_BRIDGE_URL: 'http://127.0.0.1:' + server.address().port, FUND_EVAL_BRIDGE_TOKEN: token },
    close: () => {
      lifetime.abort()
      return new Promise(resolve => { server.close(resolve); server.closeAllConnections() })
    },
  }
}
