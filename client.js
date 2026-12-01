window.__ModuleLoader__.load({
  id: 'dsh-fund-agent-eval',
  factory(require) {
    const React = require('react')
    const title = '基金问答 Agent 评测'
    const id = 'dsh-fund-agent-eval'
    function apply(ctx) {
      ctx.effect(() => ctx.sidebarRightTabs.register({
        id, kind: id, title: () => title,
        guide: [{ id: 'open', order: 45, title: () => title, description: () => '导入轨迹、运行评分并查看归因' }],
      }))
      function LaunchPage({ useTabInfo }) {
        const { tab } = useTabInfo()
        const [attempt, retry] = React.useReducer(n => n + 1, 0)
        const [error, setError] = React.useState('')
        const actions = React.useRef(tab.actions)
        actions.current = tab.actions
        React.useEffect(() => {
          const abort = new AbortController()
          setError('')
          async function open() {
            const result = await ctx.connection.rpc.call('/api', 'fundAgentEval/open', { args: {} }, abort.signal)
            if (abort.signal.aborted) return
            if (!result.ok) throw new Error(result.error?.message || '本地服务启动失败')
            const url = new URL(result.value)
            if (url.protocol !== 'http:' || url.hostname !== '127.0.0.1' || !url.port) throw new Error('本地服务返回了无效地址')
            actions.current.openTab('browser', { params: { url: url.href }, replaceTab: true })
          }
          open().catch(e => { if (!abort.signal.aborted) setError(e.message) })
          return () => abort.abort()
        }, [attempt])
        return React.createElement('div', { style: { padding: 20 }, role: 'status' },
          error || '正在启动本机评测服务…',
          error && React.createElement('button', { onClick: retry }, '重新启动'))
      }
      ctx.effect(() => ctx.slots.inject('sidebar.right.pane.tab', () =>
        ctx.slots.register({ name: 'sidebar.right.pane.tab', key: id }, LaunchPage)))
    }
    return { inject: ['slots', 'connection', 'sidebarRightTabs'], apply }
  },
})
