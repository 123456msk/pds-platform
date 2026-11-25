/** Disk-backed, session-owned NIfTI staging. Never materialize a gzip volume in RAM. */
import { ORTHOGONAL_DIRECTORY_SUFFIX, readOrthogonalPlane, type OrthogonalFrame } from './orthogonalCache'
import type { NiftiReader } from './remoteNifti'
export interface NiftiFileSource { file?: File; url?: string; signal?: AbortSignal; cacheScope?: string }
export interface CacheProgress { loaded: number; total?: number }
const DIRECTORY = 'pds-reading-volume-cache-v1'
const BATCH_BYTES = 4 * 1024 * 1024
export const READING_CACHE_IDLE_MS = 10 * 60 * 1000
export const READING_CACHE_MAX_BYTES = 2 * 1024 * 1024 * 1024
export const READING_CACHE_MAX_FILES = 32
const CACHE_ENTRY = /^([a-f0-9]{64})\.(nii|json|planes)$/
const SWEEP_LOCK = 'pds-reading:cache-sweep'
const entries = (root: FileSystemDirectoryHandle) =>
  (root as FileSystemDirectoryHandle & { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()
type Metadata = { size: number; updated: number; scope?: string }
const leases = new Map<string, { ready: Promise<void>; release(): void; done: Promise<void> }>()
const leaseName = (id: string) => `pds-reading:in-use:${id}`

export function supportsIndexedNiftiCache() {
  return !navigator.storage?.getDirectory && typeof indexedDB !== 'undefined' && typeof DecompressionStream === 'function'
}

async function digest(key: string) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(key))
  return [...new Uint8Array(bytes)].map(value => value.toString(16).padStart(2, '0')).join('')
}
async function directory(create = true) {
  if (!navigator.storage?.getDirectory) throw new Error('当前浏览器无法建立本地切片缓存，请使用最新版 Chrome 或 Edge，并通过本机地址或 HTTPS 打开平台')
  return (await navigator.storage.getDirectory()).getDirectoryHandle(DIRECTORY, { create })
}
async function locked<T>(id: string, callback: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (navigator.locks) return navigator.locks.request(`pds-reading:${id}`, { mode: 'exclusive', ...(signal ? { signal } : {}) }, callback)
  return callback()
}
async function removeEntry(root: FileSystemDirectoryHandle, name: string) {
  try { await root.removeEntry(name) } catch (cause) { if (!(cause instanceof DOMException && cause.name === 'NotFoundError')) throw cause }
}
/** Keep a shared lease while the worker can still read its File snapshot or index. */
function retain(id: string) {
  if (!navigator.locks) return
  const previous = leases.get(id)
  if (previous) return previous.ready
  let release!: () => void
  let acquired!: () => void
  let failed!: (error: unknown) => void
  const holding = new Promise<void>(resolve => { release = resolve })
  const ready = new Promise<void>((resolve, reject) => { acquired = resolve; failed = reject })
  const done = navigator.locks.request<void>(leaseName(id), { mode: 'shared' }, async () => {
    acquired()
    await holding
  }).catch(error => { leases.delete(id); failed(error) })
  leases.set(id, { ready, release, done })
  return ready
}
async function relinquish(id: string) {
  const lease = leases.get(id)
  if (!lease) return
  leases.delete(id); lease.release()
  await lease.done
}
/** Protect an open examination's volume even when no viewport is using it. */
export async function holdReadingVolume(cacheKey: string, signal: AbortSignal, indexed = false): Promise<void> {
  if (indexed) return (await import('./indexedNiftiStore')).holdIndexedNifti(cacheKey, signal)
  if (!navigator.locks || signal.aborted) return
  const id = await digest(cacheKey)
  if (signal.aborted) return
  await navigator.locks.request(leaseName(id), { mode: 'shared', signal }, () => {
    if (signal.aborted) return
    return new Promise<void>(resolve => signal.addEventListener('abort', () => resolve(), { once: true }))
  })
}

async function record(root: FileSystemDirectoryHandle, name: string, size: number, scope?: string) {
  const output = await (await root.getFileHandle(name, { create: true })).createWritable()
  try { await output.write(JSON.stringify({ size, updated: Date.now(), scope })); await output.close() }
  catch (cause) { await output.abort().catch(() => {}); throw cause }
}
function readCacheFile(root: FileSystemDirectoryHandle, name: string) {
  return root.getFileHandle(name).then(handle => handle.getFile()).catch(() => undefined)
}
async function parseMetadata(file: File | undefined): Promise<Metadata | undefined> {
  if (!file) return
  try {
    const metadata = JSON.parse(await file.text()) as Metadata
    if (Number.isFinite(metadata.size) && Number.isFinite(metadata.updated)) return metadata
  } catch { /* An interrupted writer may not have a completion record. */ }
}
async function readMetadata(root: FileSystemDirectoryHandle, id: string) {
  return parseMetadata(await readCacheFile(root, `${id}.json`))
}
async function cached(root: FileSystemDirectoryHandle, id: string) {
  try {
    const metadata = await readMetadata(root, id)
    const file = await (await root.getFileHandle(`${id}.nii`)).getFile()
    if (metadata && file.size === metadata.size && file.size >= 348) return { file, metadata }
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

async function decodedStream(source: NiftiFileSource) {
  const input = await openStream(source)
  if (!input.gzip) return { stream: input.stream, total: input.total }
  if (typeof DecompressionStream === 'undefined') { await input.stream.cancel(); throw new Error('当前浏览器不支持流式解压，请升级 Chrome 或 Edge') }
  // File/fetch streams contain ordinary ArrayBuffer-backed bytes, never shared buffers.
  return { stream: (input.stream as ReadableStream<BufferSource>).pipeThrough(new DecompressionStream('gzip')), total: undefined }
}

async function plainFile(file: File) {
  const magic = new Uint8Array(await file.slice(0, 2).arrayBuffer())
  return magic[0] !== 31 || magic[1] !== 139
}

export async function prepareIndexedReadingFile(source: NiftiFileSource, cacheKey: string, progress?: (value: CacheProgress) => void): Promise<NiftiReader> {
  source.signal?.throwIfAborted()
  if (source.file && await plainFile(source.file)) return source.file
  const { prepareIndexedNifti } = await import('./indexedNiftiStore')
  return prepareIndexedNifti(cacheKey, source.cacheScope, () => decodedStream(source), source.signal, progress)
}

export async function prepareNiftiFile(source: NiftiFileSource, cacheKey: string, progress?: (value: CacheProgress) => void): Promise<File> {
  source.signal?.throwIfAborted()
  if (source.file && await plainFile(source.file)) return source.file
  const id = await digest(cacheKey)
  const scope = source.cacheScope ? await digest(`scope:${source.cacheScope}`) : undefined
  await retain(id)
  return locked(id, async () => {
    const root = await directory()
    const previous = await cached(root, id)
    if (previous) {
      if (Date.now() - previous.metadata.updated > 60000 || (scope && scope !== previous.metadata.scope)) {
        await record(root, `${id}.json`, previous.file.size, scope ?? previous.metadata.scope)
      }
      return previous.file
    }
    await removeEntry(root, `${id}.json`)
    let writer: FileSystemWritableFileStream | undefined
    let reader: ReadableStreamDefaultReader<Uint8Array> | undefined
    try {
      const { stream, total } = await decodedStream(source)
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
        if (Date.now() - lastProgress > 150) { progress?.({ loaded, total }); lastProgress = Date.now() }
      }
      await flush(); await writer.close(); writer = undefined
      const file = await (await root.getFileHandle(`${id}.nii`)).getFile()
      const header = new DataView(await file.slice(0, 4).arrayBuffer())
      if (header.byteLength !== 4 || ![348, 540].includes(header.getInt32(0, true)) && ![348, 540].includes(header.getInt32(0, false))) throw new Error('解压结果不是有效的 NIfTI 影像')
      await record(root, `${id}.json`, file.size, scope)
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
  }, source.signal).catch(async error => { await relinquish(id); throw error })
}

/** Remove an owned temporary copy after its caller finishes, unless another tab is reading it. */
export async function releaseNiftiFile(cacheKey: string, indexed = false): Promise<void> {
  if (indexed) return (await import('./indexedNiftiStore')).removeIndexedNifti(cacheKey)
  if (!navigator.storage?.getDirectory) return
  const id = await digest(cacheKey)
  await relinquish(id)
  const root = await directory(false).catch(() => undefined)
  if (!root) return
  await whenIdle(id, async () => {
    await removeCachedVolume(root, id)
    return true
  })
}

export async function touchNiftiFile(cacheKey: string, indexed = false): Promise<void> {
  if (indexed) return (await import('./indexedNiftiStore')).touchIndexedNifti(cacheKey)
  if (!navigator.storage?.getDirectory) return
  const root = await directory(false).catch(() => undefined)
  if (!root) return
  const id = await digest(cacheKey)
  await locked(id, async () => {
    const metadata = await readMetadata(root, id)
    if (metadata && Date.now() - metadata.updated > 60000) await record(root, `${id}.json`, metadata.size, metadata.scope)
  })
}

export async function readNiftiOrthogonalPlane(cacheKey: string, frame: OrthogonalFrame, axis: 0 | 1, slice: number, reportSize?: (size: number) => void) {
  try {
    const root = await directory(), id = await digest(cacheKey)
    // Uncompressed local files skip staging but may still own a disk index.
    await retain(id)
    return await readOrthogonalPlane(root, id, frame, axis, slice, reportSize)
  }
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

async function whenIdle(id: string, operation: () => Promise<boolean>) {
  if (!navigator.locks) return locked(id, operation)
  return navigator.locks.request(leaseName(id), { mode: 'exclusive', ifAvailable: true },
    lock => lock ? locked(id, operation) : false)
}
async function removeCachedVolume(root: FileSystemDirectoryHandle, id: string) {
  await removeOrthogonalFiles(root, id)
  await removeEntry(root, `${id}.json`)
  await removeEntry(root, `${id}.nii`)
}
type DiskEntry = { id: string; bytes: number; updated: number; scope?: string }
async function inspectVolume(root: FileSystemDirectoryHandle, id: string): Promise<DiskEntry | undefined> {
  const [image, descriptor, index] = await Promise.all([
    readCacheFile(root, `${id}.nii`), readCacheFile(root, `${id}.json`),
    root.getDirectoryHandle(id + ORTHOGONAL_DIRECTORY_SUFFIX).catch(() => undefined),
  ])
  if (!image && !descriptor && !index) return
  const metadata = await parseMetadata(descriptor)
  let bytes = (image?.size ?? 0) + (descriptor?.size ?? 0)
  let updated = Math.max(image?.lastModified ?? 0, descriptor?.lastModified ?? 0, metadata?.updated ?? 0)
  if (index) {
    for await (const [, handle] of entries(index)) {
      if (handle.kind !== 'file') continue
      const file = await (handle as FileSystemFileHandle).getFile().catch(() => undefined)
      if (file) { bytes += file.size; updated = Math.max(updated, file.lastModified) }
    }
  }
  return { id, bytes, updated, scope: metadata?.scope }
}

/** Count this origin's rebuildable copies, including files from previous tabs and browser runs. */
export async function cleanupStaleNiftiFiles(endedScope?: string): Promise<void> {
  if (supportsIndexedNiftiCache() || (endedScope && typeof indexedDB !== 'undefined')) {
    const { cleanupIndexedNifti } = await import('./indexedNiftiStore')
    await cleanupIndexedNifti({ idleMs: READING_CACHE_IDLE_MS, maxBytes: READING_CACHE_MAX_BYTES, maxFiles: READING_CACHE_MAX_FILES, endedScope }).catch(() => undefined)
  }
  // Without cross-tab coordination we can't confirm that an existing file is idle.
  if (!navigator.storage?.getDirectory || !navigator.locks) return
  const scope = endedScope ? await digest(`scope:${endedScope}`) : undefined
  const sweep = async () => {
    const root = await directory(false).catch(() => undefined)
    if (!root) return
    const ids = new Set<string>()
    for await (const [name] of entries(root)) {
      const match = CACHE_ENTRY.exec(name)
      if (match) ids.add(match[1])
    }
    const files: DiskEntry[] = []
    for (const id of ids) {
      const file = await inspectVolume(root, id).catch(() => undefined)
      if (file) files.push(file)
    }
    let bytes = files.reduce((sum, file) => sum + file.bytes, 0), count = files.length
    for (const file of files.sort((a, b) => a.updated - b.updated)) {
      const ended = scope !== undefined && file.scope === scope
      const idle = Date.now() - file.updated >= READING_CACHE_IDLE_MS
      const overBudget = bytes > READING_CACHE_MAX_BYTES || count > READING_CACHE_MAX_FILES
      if (scope ? !ended : !idle && !overBudget) continue
      const removed = await whenIdle(file.id, async () => {
        const current = await inspectVolume(root, file.id)
        if (!current) return true
        const stillEnded = scope !== undefined && current.scope === scope
        if (!stillEnded && current.updated > file.updated) return false
        await removeCachedVolume(root, file.id)
        return true
      }).catch(() => false)
      if (removed) { bytes -= file.bytes; count-- }
    }
  }
  // A logout does not wait on an idle scan from a suspended tab. Each file is
  // already protected by its own usage and write locks.
  if (scope) await sweep()
  else await navigator.locks.request<void>(SWEEP_LOCK, { mode: 'exclusive', ifAvailable: true }, async lock => { if (lock) await sweep() })
}
