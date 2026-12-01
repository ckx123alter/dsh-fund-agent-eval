import { Remote, TypertRemoteService } from '@deepseek-ai/dsh-typert-protocol'
import { createLauncher } from './launcher.js'
import { startAccountBridge } from './account-bridge.js'

export default class FundAgentEval extends TypertRemoteService {
  constructor(ctx) {
    super(ctx, 'fundAgentEval')
    this.launcher = createLauncher()
    this.accountBridge = () => startAccountBridge(ctx)
    this.bridge = undefined
    ctx.effect(() => async () => {
      try { await (await this.bridge)?.close() }
      finally { await this.launcher.close() }
    })
  }

  async open() {
    if (this.ctx.invocation?.peer.principal.kind !== 'owner') {
      throw new Error('请从本机 DSH 桌面端打开评测工具。')
    }
    this.bridge ??= this.accountBridge().catch(error => { this.bridge = undefined; throw error })
    return this.launcher.open((await this.bridge).env)
  }
}

// Apply DSH's public @Remote decorator using its JavaScript initializer.
Remote(FundAgentEval.prototype.open, {
  kind: 'method', name: 'open',
  addInitializer(initialize) { initialize.call(Object.create(FundAgentEval.prototype)) },
})
