import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'

test('the index advances past all previously published versions and supports a repeat run', t => {
  const dir = mkdtempSync(join(tmpdir(), 'dsh-release-test-'))
  t.after(() => rmSync(dir, { recursive: true, force: true }))
  const git = (...args) => execFileSync('git', args, { cwd: dir, encoding: 'utf8' }).trim()
  const save = (name, data) => writeFileSync(join(dir, name), JSON.stringify(data))
  const commit = () => { git('add', '.'); git('commit', '-qm', 'fixture') }
  const manifest = version => save('package.json', { name: 'fund-eval', version, files: ['host.js'] })
  const generate = () => spawnSync(process.execPath, ['scripts/update-index.mjs'], {
    cwd: dir, env: { ...process.env, GITHUB_REPOSITORY: 'example/fund-eval' }, encoding: 'utf8',
  })
  git('init', '-q')
  git('config', 'user.name', 'test')
  git('config', 'user.email', 'test@example.invalid')
  mkdirSync(join(dir, 'scripts'))
  copyFileSync(new URL('../scripts/update-index.mjs', import.meta.url), join(dir, 'scripts/update-index.mjs'))
  writeFileSync(join(dir, 'host.js'), 'export default 1')
  for (const version of ['1.1.9', '1.0.0']) {
    manifest(version)
    commit()
    save('index.json', {plugins: [{name: 'fund-eval', versions: [{version, source: {commit: git('rev-parse', 'HEAD')}}]}]})
    commit()
  }
  writeFileSync(join(dir, 'host.js'), 'export default 2')
  for (const version of ['1.0.0', '1.1.9']) {
    manifest(version)
    commit()
    const result = generate()
    assert.notEqual(result.status, 0)
    assert.match(result.stderr, /必须高于.*1\.1\.9/)
  }
  manifest('1.1.10')
  commit()
  const sha = git('rev-parse', 'HEAD')
  const result = generate()
  assert.equal(result.status, 0, result.stderr)
  const release = JSON.parse(readFileSync(join(dir, 'index.json'))).plugins[0].versions[0]
  assert.equal(release.version, '1.1.10')
  assert.equal(release.source.commit, sha)
  commit()
  assert.equal(generate().status, 0)
  assert.equal(git('status', '--porcelain'), '')
})
