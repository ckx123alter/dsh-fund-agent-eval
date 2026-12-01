// Build an installable DSH index from the repository and the exact source revision.
import { execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))
const git = (...args) => execFileSync('git', args, { cwd: root, encoding: 'utf8' }).trim()
const repository = process.env.GITHUB_REPOSITORY || git('remote', 'get-url', 'origin')
const slug = repository.replace(/^(?:https:\/\/github\.com\/|git@github\.com:)/, '').replace(/\.git$/, '')
if (!/^[\w.-]+\/[\w.-]+$/.test(slug)) throw new Error('请设置 GitHub origin 或 GITHUB_REPOSITORY=owner/repo')
const commit = git('rev-parse', 'HEAD')
const timestamp = Number(git('show', '-s', '--format=%ct', commit))
const manifest = JSON.parse(readFileSync(new URL('../package.json', import.meta.url)))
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
