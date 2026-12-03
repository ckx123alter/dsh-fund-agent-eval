// Build an installable DSH index from the repository and the exact source revision.
import { execFileSync, spawnSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8' }).trim()
const repository = process.env.GITHUB_REPOSITORY || git('remote', 'get-url', 'origin')
const slug = repository.replace(/^(?:https:\/\/github\.com\/|git@github\.com:)/, '').replace(/\.git$/, '')
if (!/^[\w.-]+\/[\w.-]+$/.test(slug)) throw new Error('请设置 GitHub origin 或 GITHUB_REPOSITORY=owner/repo')
const commit = git('rev-parse', 'HEAD')
const timestamp = Number(git('show', '-s', '--format=%ct', commit))
const manifest = JSON.parse(git('show', commit + ':package.json'))
if (git('rev-parse', '--is-shallow-repository') === 'true') throw new Error('发布检查需要完整 Git 历史。')
if (JSON.stringify(JSON.parse(readFileSync(new URL('../package.json', import.meta.url)))) !== JSON.stringify(manifest)) {
  throw new Error('请先提交插件清单，再为该提交生成安装索引。')
}

function versionParts(value) {
  if (!/^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/.test(value)) throw new Error('需要有效的三段正式版本号：' + value)
  return value.split('.').map(BigInt)
}

function compareVersions(a, b) {
  const left = versionParts(a), right = versionParts(b)
  for (let i = 0; i < 3; i++) {
    if (left[i] !== right[i]) return left[i] > right[i] ? 1 : -1
  }
  return 0
}

versionParts(manifest.version)
const history = git('log', '--first-parent', '--diff-filter=AM', '--format=%H', '--', 'index.json').split(/\s+/).filter(Boolean)
let highest
for (const revision of history) {
  const published = JSON.parse(git('show', revision + ':index.json'))
  const versions = published.plugins.find(p => p.name === manifest.name)?.versions || []
  for (const release of versions) {
    if (!highest || compareVersions(release.version, highest) > 0) highest = release.version
  }
}
// Re-running the job after the bot committed the index must be idempotent.
if (history.length) {
  const lastIndex = JSON.parse(git('show', 'HEAD:index.json'))
  const indexed = lastIndex.plugins.find(p => p.name === manifest.name)?.versions?.[0]
  if (indexed?.version === manifest.version && /^[0-9a-f]{40}$/.test(indexed.source?.commit || '')) {
    const diff = spawnSync('git', ['diff', '--quiet', indexed.source.commit, commit, '--', 'package.json', ...manifest.files], {cwd: root})
    if (diff.status === 0) {
      console.log('该构建已收录，索引无需更新。')
      process.exit(0)
    }
    if (diff.status !== 1) throw new Error('无法核对上一次索引中的源码提交。')
  }
}
if (highest && compareVersions(manifest.version, highest) <= 0) {
  throw new Error('清单版本 ' + manifest.version + ' 必须高于已发布的最高版本 ' + highest)
}
const url = 'https://github.com/' + slug
const index = {
  format: 1, title: { zh: '基金问答 Agent 评测', en: 'Fund Agent Evaluation' },
  plugins: [{ name: manifest.name, title: { zh: '基金问答 Agent 评测', en: 'Fund Agent Evaluation' },
    description: { zh: manifest.description, en: 'Import fund QA traces, score six metrics, and review failure diagnoses on your computer.' },
    author: slug.split('/')[0],
    repository: { url }, metadata: { keywords: manifest.keywords },
    versions: [{ version: manifest.version, publishTimestamp: timestamp, engines: manifest.engines,
      source: { type: 'git', url, commit } }] }],
}
writeFileSync(new URL('../index.json', import.meta.url), JSON.stringify(index, null, 2) + '\n')
