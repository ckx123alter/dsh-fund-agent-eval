import { Remote, TypertRemoteService } from '@deepseek-ai/dsh-typert-protocol'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { attachmentWaitState } from './attachment-context.js'
import { chatTools } from './chat-tools.js'
import { createLauncher } from './launcher.js'
import { startAccountBridge } from './account-bridge.js'

export default class FundAgentEval extends TypertRemoteService {
  static inject = ['tools', 'attachments', 'systemPrompt', 'fs', 'workingDirectory']

  constructor(ctx) {
    super(ctx, 'fundAgentEval')
    this.launcher = createLauncher()
    this.accountBridge = () => startAccountBridge(ctx)
    this.bridge = undefined
    const waiting = attachmentWaitState()
    ctx.systemPrompt.context({
      name: 'fund-agent-eval:attachment', order: 100, interpolate: false,
      text: ({ agent }) => agent ? waiting.hint(agent.session) : '',
    })
    const ensureService = async () => this.launcher.ensureService(await this.bridgeEnv())
    for (const tool of chatTools(defineTool, ensureService, ctx, waiting)) {
      ctx.tools.register(tool)
    }
    ctx.effect(() => async () => {
      try { await (await this.bridge)?.close() }
      finally { await this.launcher.close() }
    })
  }

  async bridgeEnv() {
    this.bridge ??= this.accountBridge().catch(error => { this.bridge = undefined; throw error })
    return (await this.bridge).env
  }

  async open() {
    if (this.ctx.invocation?.peer.principal.kind !== 'owner') {
      throw new Error('请从本机 DSH 桌面端打开评测工具。')
    }
    return this.launcher.open(await this.bridgeEnv())
  }
}

// Apply DSH's public @Remote decorator using its JavaScript initializer.
Remote(FundAgentEval.prototype.open, {
  kind: 'method', name: 'open',
  addInitializer(initialize) { initialize.call(Object.create(FundAgentEval.prototype)) },
})
