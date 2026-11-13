/** Disk-backed, session-owned NIfTI staging. Never materialize a gzip volume in RAM. */
import { ORTHOGONAL_DIRECTORY_SUFFIX, readOrthogonalPlane, type OrthogonalFrame } from './orthogonalCache'
export interface NiftiFileSource { file?: File; url?: string; signal?: AbortSignal }
export interface CacheProgress { loaded: number; total?: number }
const DIRECTORY = 'pds-reading-volume-cache-v1'
const BATCH_BYTES = 4 * 1024 * 1024
const STALE_AFTER = 12 * 60 * 60 * 1000
const CACHE_FILE = /^[a-f0-9]{64}\.(nii|json)$/

async function digest(key: string) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key))
  return [...new Uint8Array(bytes)].map(value => value.toString(16).padStart(2, '0')).join('')
}
async function directory() {
  if (!navigator.storage?.getDirectory) throw new Error('当前浏览器无法建立本地切片缓存，请使用最新版 Chrome 或 Edge，并通过本机地址或 HTTPS 打开平台')
  return (await navigator.storage.getDirectory()).getDirectoryHandle(DIRECTORY, { create: true })
}
async function locked<T>(id: string, callback: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (navigator.locks) return navigator.locks.request(`pds-reading:${id}`, { mode: 'exclusive', ...(signal ? { signal } : {}) }, callback)
  return callback()
}
async function removeEntry(root: FileSystemDirectoryHandle, name: string) {
  try { await root.removeEntry(name) } catch (cause) { if (!(cause instanceof DOMException && cause.name === 'NotFoundError')) throw cause }
}
async function record(root: FileSystemDirectoryHandle, name: string, size: number) {
  const output = await (await root.getFileHandle(name, { create: true })).createWritable()
  try { await output.write(JSON.stringify({ size, updated: Date.now() })); await output.close() }
  catch (cause) { await output.abort().catch(() => {}); throw cause }
}
async function cached(root: FileSystemDirectoryHandle, id: string) {
  try {
    const metadata = JSON.parse(await (await (await root.getFileHandle(`${id}.json`)).getFile()).text()) as { size: number; updated: number }
    const file = await (await root.getFileHandle(`${id}.nii`)).getFile()
    if (file.size === metadata.size && file.size >= 348) return { file, updated: metadata.updated }
  } catch { /* Incomplete or missing staging is rebuilt under the same writer lock. */ }
  return null
}

async function openStream(source: NiftiFileSource): Promise<{ stream: ReadableStream<Uint8Array>; gzip: boolean; total?: number }> {
  let stream: ReadableStream<Uint8Array>, total: number | undefined
  if (source.file) { stream = source.file.stream(); total = source.file.size }
  else {
    const url = new URL(source.url || '', globalThis.location.origin)
    if (!source.url || url.origin !== globalThis.location.origin || !url.pathname.startsWith('/api/')) throw new Error('影像地址必须来自当前平台')
    const response = await fetch(url.href, { credentials: 'same-origin', signal: source.signal })
    if (!response.ok) throw new Error(response.status === 401 ? 'SESSION_EXPIRED' : `影像读取失败（${response.status}）`)
    if (!response.body) throw new Error('浏览器未提供影像读取流')
    stream = response.body
    const length = Number(response.headers.get('content-length'))
    if (length > 0 && !response.headers.get('content-encoding')) total = length
  }
  const reader = stream.getReader(), prefix: Uint8Array[] = []
  let size = 0
  while (size < 2) {
    const value = await reader.read()
    if (value.done) break
    prefix.push(value.value); size += value.value.byteLength
  }
  if (size < 2) { await reader.cancel(); throw new Error('影像文件为空或不完整') }
  const first = prefix[0]![0], second = prefix[0]!.length > 1 ? prefix[0]![1] : prefix[1]![0]
  let index = 0
  const replay = new ReadableStream<Uint8Array>({
    async pull(controller) {
      if (source.signal?.aborted) { await reader.cancel(); controller.error(new DOMException('Cancelled', 'AbortError')); return }
      if (index < prefix.length) { controller.enqueue(prefix[index++]!); return }
      try { const value = await reader.read(); if (value.done) controller.close(); else controller.enqueue(value.value) }
      catch (cause) { controller.error(cause) }
    },
    cancel(reason) { return reader.cancel(reason) },
  })
  return { stream: replay, gzip: first === 31 && second === 139, total }
}

export async function prepareNiftiFile(source: NiftiFileSource, cacheKey: string, progress?: (value: CacheProgress) => void): Promise<File> {
  source.signal?.throwIfAborted()
  if (source.file) {
    const magic = new Uint8Array(await source.file.slice(0, 2).arrayBuffer())
    if (magic[0] !== 31 || magic[1] !== 139) return source.file
  }
  const id = await digest(cacheKey)
  return locked(id, async () => {
    const root = await directory()
    const previous = await cached(root, id)
    if (previous) {
      if (Date.now() - previous.updated > 60000) await record(root, `${id}.json`, previous.file.size)
      progress?.({ loaded: previous.file.size, total: previous.file.size }); return previous.file
    }
    await removeEntry(root, `${id}.json`)
    let writer: FileSystemWritableFileStream | undefined
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
    try {
      const input = await openStream(source)
      let stream = input.stream
      if (input.gzip) {
        if (typeof DecompressionStream === 'undefined') { await stream.cancel(); throw new Error('当前浏览器不支持流式解压，请升级 Chrome 或 Edge') }
        // File/fetch streams contain ordinary ArrayBuffer-backed bytes, never shared buffers.
        stream = (stream as ReadableStream<BufferSource>).pipeThrough(new DecompressionStream('gzip'))
      }
      writer = await (await root.getFileHandle(`${id}.nii`, { create: true })).createWritable()
      reader = stream.getReader()
      let chunks: Uint8Array[] = [], batchSize = 0, loaded = 0, lastProgress = 0
      const flush = async () => {
        if (!batchSize) return
        const buffer = new Uint8Array(batchSize)
        let offset = 0
        for (const chunk of chunks) { buffer.set(chunk, offset); offset += chunk.byteLength }
        chunks = []; batchSize = 0
        await writer!.write(buffer)
      }
      while (true) {
        source.signal?.throwIfAborted()
        const value = await reader.read()
        if (value.done) break
        chunks.push(value.value); batchSize += value.value.byteLength; loaded += value.value.byteLength
        if (batchSize >= BATCH_BYTES) await flush()
        if (Date.now() - lastProgress > 150) { progress?.({ loaded, total: input.gzip ? undefined : input.total }); lastProgress = Date.now() }
      }
      await flush(); await writer.close(); writer = undefined
      const file = await (await root.getFileHandle(`${id}.nii`)).getFile()
      const header = new DataView(await file.slice(0, 4).arrayBuffer())
      if (header.byteLength !== 4 || ![348, 540].includes(header.getInt32(0, true)) && ![348, 540].includes(header.getInt32(0, false))) throw new Error('解压结果不是有效的 NIfTI 影像')
      await record(root, `${id}.json`, file.size)
      progress?.({ loaded: file.size, total: file.size })
      return file
    } catch (cause) {
      await reader?.cancel().catch(() => {})
      await writer?.abort().catch(() => {})
      await removeEntry(root, `${id}.nii`).catch(() => {})
      await removeEntry(root, `${id}.json`).catch(() => {})
      if (cause instanceof DOMException && cause.name === 'QuotaExceededError') throw new Error('浏览器本地缓存空间不足，请关闭不再使用的影像或释放磁盘空间后重试')
      throw cause
    }
  }, source.signal)
}

/** Call only after the final viewport lease is released and its workers have stopped. */
export async function releaseNiftiFile(cacheKey: string): Promise<void> {
  if (!navigator.storage?.getDirectory) return
  const id = await digest(cacheKey)
  await locked(id, async () => {
    const root = await directory()
    await removeOrthogonalFiles(root, id)
    await removeEntry(root, `${id}.json`)
    await removeEntry(root, `${id}.nii`)
  })
}

export async function readNiftiOrthogonalPlane(cacheKey: string, frame: OrthogonalFrame, axis: 0 | 1, slice: number, reportSize?: (size: number) => void) {
  try { return await readOrthogonalPlane(await directory(), await digest(cacheKey), frame, axis, slice, reportSize) }
  catch { return undefined }
}
async function removeOrthogonalFiles(root: FileSystemDirectoryHandle, id: string) {
  const action = async () => {
    try { await root.removeEntry(id + ORTHOGONAL_DIRECTORY_SUFFIX, { recursive: true }) }
    catch (error) { if (!(error instanceof DOMException && error.name === 'NotFoundError')) throw error }
  }
  // Index writers never acquire the staging lock: axial reads can proceed during cold indexing.
  if (navigator.locks) await navigator.locks.request(`pds-reading-index:${id}`, { mode: 'exclusive' }, action)
  else await action()
}

/** Recover abandoned temporary files after a browser crash, confined to this cache. */
export async function cleanupStaleNiftiFiles(): Promise<void> {
  if (!navigator.storage?.getDirectory) return
  const root = await directory(), stale = new Set<string>()
  for await (const [name, handle] of (root as FileSystemDirectoryHandle & { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()) {
    if (/^[a-f0-9]{64}\.planes$/.test(name) && handle.kind === 'directory') {
      let newest = 0
      for await (const [, child] of (handle as FileSystemDirectoryHandle & { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()) if (child.kind === 'file') newest = Math.max(newest, (await (child as FileSystemFileHandle).getFile()).lastModified)
      if (Date.now() - newest > STALE_AFTER) stale.add(name.slice(0, -ORTHOGONAL_DIRECTORY_SUFFIX.length))
      continue
    }
    if (!CACHE_FILE.test(name) || handle.kind !== 'file') continue
    const file = await (handle as FileSystemFileHandle).getFile()
    if (Date.now() - file.lastModified > STALE_AFTER) stale.add(name.split('.')[0]!)
  }
  for (const id of stale) await locked(id, async () => {
    try {
      const metadata = JSON.parse(await (await (await root.getFileHandle(`${id}.json`)).getFile()).text()) as { updated: number }
      if (Number.isFinite(metadata.updated) && Date.now() - metadata.updated <= STALE_AFTER) return
    } catch { /* An interrupted writer has no completion record. */ }
    const file = await cached(root, id)
    if (file && Date.now() - file.file.lastModified <= STALE_AFTER) return
    await removeOrthogonalFiles(root, id)
    await removeEntry(root, `${id}.json`); await removeEntry(root, `${id}.nii`)
  })
}
