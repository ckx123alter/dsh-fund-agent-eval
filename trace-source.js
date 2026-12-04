import { createHash } from 'node:crypto'
import { openAsBlob } from 'node:fs'
import { isAbsolute } from 'node:path'

const maxBytes = 256 * 1024 * 1024

function checkSize(size) {
  if (size > maxBytes) throw new Error('轨迹文件超过 256 MiB。')
}

export async function prepareTraceSource(ref, { attachments, fs }, signal) {
  signal.throwIfAborted()
  if (ref.kind !== 'path') {
    checkSize(ref.bytes)
    return {
      name: ref.name,
      digest: ref.attachmentId.slice(7),
      async openBlob() {
        const path = attachments.fileHostPath(ref)
        if (!path) throw new Error('当前 DSH 附件存储无法读取此文件，请在右侧面板导入。')
        return openAsBlob(path)
      },
    }
  }
  if (!isAbsolute(ref.path) && !ref.cwd) throw new Error('无法确定引用时的工作目录，请重新用 @ 选择轨迹文件。')
  const target = await fs.resolve(ref.path, { cwd: ref.cwd, signal })
  const info = await fs.stat(target, signal)
  if (info?.type !== 'file') throw new Error('找不到引用的轨迹文件，请检查文件是否已移动，并用 @ 重新选择。')
  checkSize(info.size)
  const path = fs.processPath(target)
  if (fs.processPathFromHostPath(path) !== path) throw new Error('此引用不在 DSH 桌面端可读取的本机文件系统中，请上传 JSONL 附件。')
  // A file-backed Blob checks for changes on every read. Hash and upload the same snapshot.
  try {
    const blob = await openAsBlob(path)
    checkSize(blob.size)
    const hash = createHash('sha256')
    for await (const chunk of blob.stream()) {
      signal.throwIfAborted()
      hash.update(chunk)
    }
    return { name: ref.name, digest: hash.digest('hex'), openBlob: () => blob }
  } catch (error) {
    signal.throwIfAborted()
    if (error.name !== 'NotReadableError' && error.code !== 'ENOENT') throw error
    throw new Error('读取期间轨迹文件已变化或无法访问，请重新选择。', { cause: error })
  }
}
