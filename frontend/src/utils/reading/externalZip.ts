/** Seek the ZIP directory and inflate one selected member at a time in the import worker. */
import { WORKSPACE_MANIFEST, parseWorkspaceManifest } from './workspaceFormat'
import { randomId } from '../randomId'
const MAX_ENTRY = 1024 * 1024 * 1024
const MAX_EXTRACTED = 2 * 1024 * 1024 * 1024
const BUFFERED_ENTRY_BYTES = 32 * 1024 * 1024
const BUFFERED_ARCHIVE_BYTES = 64 * 1024 * 1024
export const EXTERNAL_CACHE_NAMESPACE = 'pds-external-reading'
const crcTable = new Uint32Array(256)
for (let n = 0; n < 256; n++) {
  let value = n
  for (let bit = 0; bit < 8; bit++) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1
  crcTable[n] = value >>> 0
}
const view = (bytes: Uint8Array) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
const safe = (value: bigint) => { const n = Number(value); if (!Number.isSafeInteger(n)) throw new Error('ZIP 文件偏移过大'); return n }
const read = async (blob: Blob, start: number, size: number) => {
  if (start < 0 || start + size > blob.size) throw new Error('ZIP 目录或条目已损坏')
  return new Uint8Array(await blob.slice(start, start + size).arrayBuffer())
}
export async function* externalZipFiles(file: File, cacheDirectory: string, cacheScope?: string) {
  const tailLength = Math.min(file.size, 65557), tail = await read(file, file.size - tailLength, tailLength), tailView = view(tail)
  let end = -1
  for (let p = tail.length - 22; p >= 0; p--) if (tailView.getUint32(p, true) === 0x06054b50 && p + 22 + tailView.getUint16(p + 20, true) === tail.length) { end = p; break }
  if (end < 0) throw new Error('不是有效的 ZIP 文件')
  if (tailView.getUint16(end + 4, true) || tailView.getUint16(end + 6, true)) throw new Error('不支持多卷 ZIP')
  let count = tailView.getUint16(end + 10, true), offset = tailView.getUint32(end + 16, true)
  if (count === 65535 || offset === 0xffffffff) {
    const locator = view(await read(file, file.size - tail.length + end - 20, 20))
    if (locator.getUint32(0, true) !== 0x07064b50) throw new Error('ZIP64 目录缺失')
    const large = view(await read(file, safe(locator.getBigUint64(8, true)), 56))
    if (large.getUint32(0, true) !== 0x06064b50) throw new Error('ZIP64 目录无效')
    count = safe(large.getBigUint64(32, true)); offset = safe(large.getBigUint64(48, true))
  }
  if (count > 100000) throw new Error('ZIP 文件数量超过 10 万个，请拆分导入')
  let extracted = 0, buffered = 0, workspace = false
  for (let index = 0; index < count; index++) {
    const entry = view(await read(file, offset, 46))
    if (entry.getUint32(0, true) !== 0x02014b50) throw new Error('ZIP 条目无效')
    const nameLength = entry.getUint16(28, true), extraLength = entry.getUint16(30, true)
    const fields = await read(file, offset + 46, nameLength + extraLength)
    const name = new TextDecoder().decode(fields.subarray(0, nameLength)).replaceAll('\\', '/')
    let packed = entry.getUint32(20, true), size = entry.getUint32(24, true), position = entry.getUint32(42, true)
    const extra = view(fields.subarray(nameLength))
    for (let p = 0; p + 4 <= extra.byteLength;) {
      const tag = extra.getUint16(p, true), length = extra.getUint16(p + 2, true)
      if (p + 4 + length > extra.byteLength) throw new Error('ZIP 扩展信息无效')
      if (tag === 1) {
        let q = p + 4
        if (size === 0xffffffff) { size = safe(extra.getBigUint64(q, true)); q += 8 }
        if (packed === 0xffffffff) { packed = safe(extra.getBigUint64(q, true)); q += 8 }
        if (position === 0xffffffff) position = safe(extra.getBigUint64(q, true))
      }
      p += 4 + length
    }
    offset += 46 + nameLength + extraLength + entry.getUint16(32, true)
    const manifest = name.split('/').pop() === WORKSPACE_MANIFEST
    if (name.endsWith('/') || /(^|\/)\.|^__MACOSX\//.test(name) || !manifest && /\.(txt|json|csv|xml|pdf|jpg|png|exe|dll|md)$/i.test(name)) continue
    if (name.startsWith('/') || name.split('/').some(part => part === '..' || part.includes(':') || part.includes('\0'))) throw new Error('ZIP 包含不安全路径')
    if (entry.getUint16(8, true) & 1) throw new Error('暂不支持加密 ZIP，请解压后导入')
    const method = entry.getUint16(10, true)
    if (![0, 8].includes(method)) throw new Error('ZIP 压缩方式不支持，请解压后导入')
    const maxEntry = workspace ? 16 * MAX_ENTRY : MAX_ENTRY, maxExtracted = workspace ? 64 * MAX_EXTRACTED : MAX_EXTRACTED
    if (manifest && size > 4 * 1024 * 1024) throw new Error('工作区目录文件过大')
    if (size > maxEntry || extracted + size > maxExtracted || (packed > 0 && size / packed > 20000)) throw new Error('ZIP 展开量过大，请解压后按序列导入')
    const local = view(await read(file, position, 30))
    if (local.getUint32(0, true) !== 0x04034b50) throw new Error('ZIP 文件头无效')
    const start = position + 30 + local.getUint16(26, true) + local.getUint16(28, true)
    if (start + packed > file.size) throw new Error('ZIP 文件不完整')
    const content = file.slice(start, start + packed)
    let blob: Blob = content, cachePath: string | undefined
    const shouldStage = method === 8 && (size > BUFFERED_ENTRY_BYTES || buffered + size > BUFFERED_ARCHIVE_BYTES)
    let writer: FileSystemWritableFileStream | undefined, cached: FileSystemFileHandle | undefined
    if (shouldStage && typeof navigator.storage?.getDirectory === 'function') {
      try {
        const opfs = await navigator.storage.getDirectory()
        const namespace = await opfs.getDirectoryHandle(EXTERNAL_CACHE_NAMESPACE, { create: true })
        const directory = await namespace.getDirectoryHandle(cacheDirectory, { create: true })
        const key = randomId()
        cached = await directory.getFileHandle(key, { create: true }); writer = await cached.createWritable()
        cachePath = `${cacheDirectory}/${key}`
      } catch { /* IndexedDB can stage the entry when OPFS is unavailable. */ }
    }
    const useIndexed = shouldStage && !writer
    if (useIndexed && typeof indexedDB === 'undefined') {
      throw new Error('大 ZIP 条目需要浏览器本地缓存空间，请检查磁盘空间或解压后直接导入影像')
    }
    const stream = method === 8 ? content.stream().pipeThrough(new DecompressionStream('deflate-raw')) : content.stream()
    let bytes = 0, crc = 0xffffffff
    const inspect = (part: Uint8Array) => {
      bytes += part.length
      if (bytes > size || bytes > maxEntry) throw new Error('ZIP 展开数据超过声明大小')
      for (const byte of part) crc = crcTable[(crc ^ byte) & 255]! ^ (crc >>> 8)
    }
    const validate = () => {
      if (bytes !== size) throw new Error('ZIP 解压数据长度不一致')
      if (((crc ^ 0xffffffff) >>> 0) !== entry.getUint32(16, true)) throw new Error('ZIP 文件校验失败，内容已损坏')
    }
    if (useIndexed) {
      const { prepareTransientIndexedBlob } = await import('./indexedNiftiStore')
      const verified = stream.pipeThrough(new TransformStream<Uint8Array, Uint8Array>({
        transform(part, controller) { inspect(part); controller.enqueue(part) },
      }))
      try { blob = await prepareTransientIndexedBlob(cacheDirectory, cacheScope, verified, size, validate) }
      finally { await verified.cancel().catch(() => undefined) }
    } else {
      const parts: BlobPart[] = []
      const reader = stream.getReader()
      const staging = writer ? new Uint8Array(4 * 1024 * 1024) : undefined
      let staged = 0
      try {
        for (;;) {
          const part = await reader.read()
          if (part.done) break
          inspect(part.value)
          if (writer && staging) {
            for (let offset = 0; offset < part.value.length;) {
              const length = Math.min(staging.length - staged, part.value.length - offset)
              staging.set(part.value.subarray(offset, offset + length), staged); staged += length; offset += length
              if (staged === staging.length) { await writer.write(staging); staged = 0 }
            }
          }
          else if (method === 8) parts.push(part.value as Uint8Array<ArrayBuffer>)
        }
        validate()
        if (writer) {
          if (staged) await writer.write(staging!.subarray(0, staged))
          await writer.close(); writer = undefined; blob = await cached!.getFile()
        }
        else if (method === 8) { blob = new Blob(parts); buffered += size }
      } finally { await writer?.abort().catch(() => {}); await reader.cancel().catch(() => {}); reader.releaseLock() }
    }
    extracted += size
    if (manifest) { parseWorkspaceManifest(await blob.text()); workspace = true }
    yield { file: new File([blob], name, { lastModified: file.lastModified }), cachePath, index: index + 1, total: count }
  }
}
