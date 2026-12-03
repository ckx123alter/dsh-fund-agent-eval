import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

const project = dirname(fileURLToPath(import.meta.url))

function desktopRuntime() {
  if (process.platform !== 'win32' || process.arch !== 'x64') {
    throw new Error('此版本需要 Windows x64 的 DSH Desktop。')
  }
  // Electron Host and standalone Node Host have different executable locations.
  const roots = [
    process.resourcesPath && join(process.resourcesPath, 'runtime/primary-runtime/dependencies'),
    join(dirname(process.execPath), 'resources/runtime/primary-runtime/dependencies'),
    resolve(dirname(process.execPath), '../..'),
    ...Object.keys(process.env).filter(k => k.toUpperCase() === 'PATH')
      .flatMap(k => process.env[k].split(';').map(p => resolve(p, '../..'))),
  ].filter(Boolean)
  for (const root of roots) {
    const python = join(root, 'python/python.exe')
    const node = join(root, 'node/bin/node.exe')
    if (existsSync(python) && existsSync(node)) return { python, node }
  }
  throw new Error('未找到 DSH Desktop 配套的 Python 和 Node。请检查 Windows 桌面版运行环境。')
}

export function createLauncher() {
  let instance
  let disposed = false
  function start(bridgeEnv) {
    const { python, node } = desktopRuntime()
    const data = process.env.FUND_EVAL_DATA || join(process.env.LOCALAPPDATA || join(homedir(), 'AppData/Local'), 'dsh-fund-agent-eval', 'data')
    const hostKey = randomBytes(32).toString('hex')
    const child = spawn(python, ['-I', '-X', 'utf8', '-B', '-u', join(project, 'backend/bootstrap.py')], {
      cwd: project, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
      env: { ...process.env, ...bridgeEnv, FUND_EVAL_HOST_KEY: hostKey, FUND_EVAL_DATA: data, FUND_EVAL_NODE: node, PYTHONUTF8: '1' },
    })
    // Closing the pipe also stops the server if DSH exits unexpectedly.
    child.stdin.on('error', () => {})
    let errorTail = ''
    child.stderr.setEncoding('utf8').on('data', chunk => { errorTail = (errorTail + chunk).slice(-2500) })
    const closed = new Promise(resolve => child.once('close', resolve))
    const ready = new Promise((resolve, reject) => {
      const timer = setTimeout(() => { child.stdin.end(); reject(new Error('本地服务启动超时')) }, 120000)
      const lines = createInterface({ input: child.stdout })
      child.once('error', error => { clearTimeout(timer); reject(error) })
      closed.then(() => {
        clearTimeout(timer)
        if (instance?.child === child) instance = undefined
        reject(new Error(errorTail.trim().split('\n').at(-1) || '本地评测服务已退出'))
      })
      lines.on('line', async line => {
        if (!/^PORT [1-9][0-9]{0,4}$/.test(line)) return
        const base = 'http://127.0.0.1:' + line.slice(5)
        while (!disposed && child.exitCode === null && !child.stdin.writableEnded) {
          try {
            const response = await fetch(base + '/api/health', { signal: AbortSignal.timeout(1000) })
            if (response.ok && (await response.json()).service === 'dsh-fund-agent-eval') {
              clearTimeout(timer)
              resolve(base)
              return
            }
          } catch { /* Wait for FastAPI lifespan startup. */ }
          await delay(100)
        }
      })
    })
    instance = { child, ready, closed, hostKey }
    return instance
  }
  async function ensureService(bridgeEnv = {}) {
    if (disposed) throw new Error('插件已停用')
    const service = instance || start(bridgeEnv)
    const base = await service.ready
    return { base, hostKey: service.hostKey }
  }
  async function open(bridgeEnv = {}, path = '/batches') {
    const { base, hostKey } = await ensureService(bridgeEnv)
    const response = await fetch(base + '/api/session/launch', {
      method: 'POST', headers: { Authorization: 'Bearer ' + hostKey },
      redirect: 'error', signal: AbortSignal.timeout(5000),
    })
    if (!response.ok) throw new Error('无法建立本地工作台会话，请重新打开插件。')
    return base + path + '#launch=' + (await response.json()).ticket
  }
  async function close() {
    disposed = true
    if (instance) {
      instance.child.stdin.end()
      await instance.closed
    }
  }
  return { ensureService, open, close }
}
