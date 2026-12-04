import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, rm, stat, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { basename, join, resolve } from 'node:path'
import test from 'node:test'
import { prepareTraceSource } from '../trace-source.js'

const signal = new AbortController().signal
const fs = {
  resolve: (path, { cwd }) => resolve(cwd, path),
  stat: async path => ({ type: 'file', size: (await stat(path)).size }),
  processPath: path => path,
  processPathFromHostPath: path => path,
}

test('references hash the exact upload bytes and reject a file changed before upload', async t => {
  const cwd = await mkdtemp(join(tmpdir(), 'fund-ref-'))
  t.after(() => rm(cwd, { recursive: true, force: true }))
  const name = '轨迹 sample.jsonl'
  const path = join(cwd, name)
  const bytes = Buffer.from('\uFEFF{"id":1}\r\n', 'utf8')
  await writeFile(path, bytes)
  const source = await prepareTraceSource({ kind: 'path', path: name, name, cwd }, { fs }, signal)
  assert.equal(source.digest, createHash('sha256').update(bytes).digest('hex'))
  assert.deepEqual(Buffer.from(await source.openBlob().arrayBuffer()), bytes)
  await writeFile(path, Buffer.from('changed file'))
  await assert.rejects(source.openBlob().arrayBuffer())
})

test('oversize, missing, and non-host files stop before a local blob is opened', async () => {
  const path = resolve('oversize.jsonl')
  const ref = { kind: 'path', name: basename(path), path }
  const prepare = overrides => prepareTraceSource(ref, { fs: { ...fs, ...overrides } }, signal)
  await assert.rejects(prepare({ stat: () => ({ type: 'file', size: 256 * 1024 * 1024 + 1 }) }), /256 MiB/)
  await assert.rejects(prepare({ stat: () => undefined }), /找不到/)
  await assert.rejects(prepare({ stat: () => ({ type: 'directory' }) }), /找不到/)
  await assert.rejects(prepare({ stat: () => ({ type: 'file', size: 12 }), processPathFromHostPath: () => undefined }), /本机文件系统/)
})
