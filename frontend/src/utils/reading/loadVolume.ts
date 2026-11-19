import type { ReadingFile, ReadingLoadOptions, ReadingVolume, VolumeRequest } from './types'
import { releaseNiftiFile } from './niftiCache'
import { DEFAULT_PIXEL_BUDGET, DEFAULT_TEXTURE_DIMENSION } from './volumeBudget'

type Entry = { identity: string; key: string; count: number; bytes: number; stagedBytes: number; indexBytes: number; used: number; removing: boolean }
const fileIds = new WeakMap<File, string>()
const entries = new Map<string, Entry>(), entriesByKey = new Map<string, Entry>()
const erasing = new Map<string, Promise<void>>()
const MAX_IDLE_DISK_BYTES = 2 * 1024 * 1024 * 1024
const MAX_IDLE_FILES = 32
const MAX_DECODED_BYTES = 128 * 1024 * 1024
const MAX_DECODED_ITEM_BYTES = 48 * 1024 * 1024
type Decoded = { dependencies: string[]; volume: ReadingVolume; bytes: number }
const decoded = new Map<string, Decoded>()
const runningSessions = new Set<{ stop(): void; background: boolean; used: number; dependencies: string[] }>()
let cacheScope = ''
export function setReadingCacheScope(scope: string) { cacheScope = scope }
let sequence = 0
let clearDicomFrames: (() => void) | undefined
const abortError = () => new DOMException('Cancelled', 'AbortError')
const localUrl = (value: string) => {
  const url = new URL(value, window.location.origin)
  if (url.origin !== window.location.origin || !url.pathname.startsWith('/api/')) throw new Error('影像地址必须来自当前平台')
  return url.href
}
function fileIdentity(file: File) {
  if (!fileIds.has(file)) fileIds.set(file, crypto.randomUUID())
  return fileIds.get(file)!
}
function identity(descriptor: ReadingFile) {
  if (descriptor.dicomFiles?.length) return `dicom:${descriptor.dicomFiles.map(fileIdentity).join(',')}`
  if (descriptor.file) return fileIdentity(descriptor.file)
  if (descriptor.url) {
    const url = new URL(localUrl(descriptor.url))
    const exam = url.pathname.match(/^\/api\/examinations\/(\d+)\//)?.[1]
    const immutable = descriptor.content_id && /^[a-f0-9]{64}$/i.test(descriptor.content_id)
    return JSON.stringify([cacheScope, immutable && exam ? exam : url.href, descriptor.content_id])
  }
  throw new Error('缺少影像文件')
}
export function remoteViewKey(descriptor: ReadingFile) {
  return cacheScope && descriptor.url && descriptor.content_id ? identity(descriptor) : ''
}
function acquire(descriptor: ReadingFile): ReadingFile {
  const id = identity(descriptor)
  let entry = entries.get(id)
  if (!entry || entry.removing) {
    entry = { identity: id, key: descriptor.url && cacheScope && (descriptor.content_id || /[?&](?:v|revision)=/.test(descriptor.url)) ? `reading:${id}` : `reading-${crypto.randomUUID()}`, count: 0, bytes: 0, stagedBytes: 0, indexBytes: 0, used: Date.now(), removing: false }
    entries.set(id, entry); entriesByKey.set(entry.key, entry)
  }
  entry.count++; entry.used = Date.now()
  return { streamable: descriptor.streamable, file: descriptor.file, url: descriptor.url ? localUrl(descriptor.url) : undefined,
    dicomFiles: descriptor.dicomFiles ? Array.from(descriptor.dicomFiles) : undefined, cacheKey: entry.key }
}
function removeDecoded(keys: Set<string>) {
  for (const [key, value] of decoded) if (value.dependencies.some(dependency => keys.has(dependency))) decoded.delete(key)
}
function erase(entry: Entry) {
  const previous = erasing.get(entry.key)
  if (previous) return previous
  const task = (async () => {
    entry.removing = true
    for (const runner of [...runningSessions]) if (runner.background && runner.dependencies.includes(entry.key)) runner.stop()
    if (entries.get(entry.identity) === entry) entries.delete(entry.identity)
    entriesByKey.delete(entry.key); removeDecoded(new Set([entry.key]))
    await releaseNiftiFile(entry.key).catch(() => undefined)
  })().finally(() => erasing.delete(entry.key))
  erasing.set(entry.key, task)
  return task
}
function trimDiskCache() {
  const idle = [...entries.values()].filter(entry => !entry.count).sort((a, b) => a.used - b.used)
  let bytes = idle.reduce((sum, entry) => sum + entry.bytes, 0), count = idle.length
  for (const entry of idle) {
    if (bytes <= MAX_IDLE_DISK_BYTES && count <= MAX_IDLE_FILES) break
    bytes -= entry.bytes; count--; void erase(entry)
  }
}
function release(descriptor: ReadingFile) {
  const entry = entriesByKey.get(descriptor.cacheKey!)
  if (!entry) return
  entry.count = Math.max(0, entry.count - 1); entry.used = Date.now()
  if (!entry.count && entry.removing) void erase(entry)
  else trimDiskCache()
}
function cloneVolume(data: ReadingVolume): ReadingVolume {
  // Image intensities are read-only in the software viewer. Only editable masks need
  // private buffers; sharing the image avoids an extra slice/preview copy per cache hit.
  return { ...data, labels: data.labels?.slice(), maskLayers: data.maskLayers?.map(layer => ({ id: layer.id, pixels: layer.pixels.slice() })) }
}
function storeDecoded(cache: Map<string, Decoded>, key: string, entry: Decoded, limit: number) {
  cache.delete(key); cache.set(key, entry)
  let total = [...cache.values()].reduce((sum, item) => sum + item.bytes, 0)
  for (const [oldKey, item] of cache) {
    if (total <= limit && cache.size <= 1024) break
    total -= item.bytes; cache.delete(oldKey)
  }
}
function decodedBytes(data: ReadingVolume) {
  return data.pixels.byteLength + (data.labels?.byteLength ?? 0) + (data.maskLayers?.reduce((sum, layer) => sum + layer.pixels.byteLength, 0) ?? 0)
}
function decodedKey(request: VolumeRequest, options: ReadingLoadOptions) {
  // A range-loaded plane must never bypass initial full staging in the workstation.
  return JSON.stringify([[request.image.cacheKey, !!request.image.streamable],
    request.masks.map(mask => [mask.zone, mask.id, mask.cacheKey, !!mask.streamable]), options])
}
function normalizeOptions(options: ReadingLoadOptions) {
  return { mode: options.mode ?? 'volume', frameIndex: options.frameIndex ?? 0, previewSlice: options.previewSlice ?? false,
    maxPixelBytes: options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, maxTextureDimension: options.maxTextureDimension ?? DEFAULT_TEXTURE_DIMENSION,
    sliceIndex: options.sliceIndex, sliceAxis: options.sliceAxis ?? 2, nativeSliceIfPreview: options.nativeSliceIfPreview ?? false }
}

export interface ReadingSession {
  load(options: ReadingLoadOptions, signal: AbortSignal, progress?: (value: { loaded: number; total?: number }) => void): Promise<ReadingVolume>
  dispose(options?: { finishStaging?: boolean }): void
}
type Pending = {
  resolve(value: ReadingVolume): void; reject(error: Error): void; progress?: (value: { loaded: number; total?: number }) => void
  cleanup(): void; aborted: boolean
}
type WorkerReply = { id?: number; idle?: boolean; cancelled?: boolean; volume?: ReadingVolume; error?: string;
  cacheKey?: string; progress?: { loaded: number; total?: number }; prepared?: { cacheKey: string; size: number }; indexed?: { cacheKey: string; size: number } }

/** One worker lives across slice changes; superseding a request never kills shared gzip staging. */
export function createReadingSession(source: VolumeRequest, settings: { cacheDecoded?: boolean } = {}): ReadingSession {
  const acquired: ReadingFile[] = []
  let request: VolumeRequest
  try {
    const image = acquire(source.image); acquired.push(image)
    const masks = source.masks.map(mask => { const descriptor = acquire(mask); acquired.push(descriptor); return { ...descriptor, zone: mask.zone, id: mask.id } })
    request = { image, masks }
  } catch (error) { acquired.forEach(release); throw error }
  const dependencies = acquired.map(descriptor => descriptor.cacheKey!)
  const pending = new Map<number, Pending>()
  const progressByFile = new Map<string, { loaded: number; total?: number }>()
  let disposed = false, released = false, worker: Worker | undefined, idle = true, expiry = 0
  const runner = { stop: () => stop(), background: false, used: Date.now(), dependencies }
  runningSessions.add(runner)
  function releaseDescriptors() { if (!released) { released = true; acquired.forEach(release) } }
  function stop(cause: Error = abortError()) {
    disposed = true
    window.clearTimeout(expiry)
    worker?.terminate(); worker = undefined; idle = true
    for (const item of pending.values()) { item.cleanup(); if (!item.aborted) item.reject(cause) }
    pending.clear(); runningSessions.delete(runner)
    releaseDescriptors()
  }
  function getWorker() {
    if (worker) return worker
    worker = new Worker(new URL('./nifti.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = ({ data }: MessageEvent<WorkerReply>) => {
      if (data.progress || data.prepared || data.indexed) {
        const key = data.indexed?.cacheKey ?? data.prepared?.cacheKey ?? data.cacheKey, entry = key ? entriesByKey.get(key) : undefined
        if (entry) {
          if (data.indexed) entry.indexBytes = Math.max(entry.indexBytes, data.indexed.size)
          else if (!data.prepared || data.prepared.size > 0) entry.stagedBytes = data.prepared?.size ?? data.progress!.loaded
          entry.bytes = entry.stagedBytes + entry.indexBytes; entry.used = Date.now(); trimDiskCache()
        }
        if (data.progress && key) {
          progressByFile.set(key, data.progress)
          const files = [...progressByFile.values()]
          const loaded = files.reduce((sum, file) => sum + file.loaded, 0)
          const total = [...new Set(dependencies)].every(dependency => progressByFile.get(dependency)?.total !== undefined)
            ? files.reduce((sum, file) => sum + file.total!, 0) : undefined
          for (const item of pending.values()) if (!item.aborted) item.progress?.({ loaded, total })
        }
        return
      }
      if (data.idle) { if (!pending.size) { idle = true; if (disposed) stop() }; return }
      const item = pending.get(data.id!)
      if (!item) return
      pending.delete(data.id!); item.cleanup()
      if (item.aborted || disposed) return
      if (data.cancelled) { item.reject(abortError()); return }
      if (data.error) {
        if (data.error === 'SESSION_EXPIRED') window.dispatchEvent(new CustomEvent('pds:session-expired', { detail: 'expired' }))
        item.reject(new Error(data.error === 'SESSION_EXPIRED' ? '登录已过期，请重新登录' : data.error))
      } else if (data.volume) item.resolve(data.volume)
      else item.reject(new Error('影像解码未返回有效数据'))
    }
    worker.onerror = event => stop(new Error(event.message || '影像解码器启动失败'))
    return worker
  }
  function loadWorker(options: ReadingLoadOptions, signal: AbortSignal, progress: Pending['progress'], workerRequest = request): Promise<ReadingVolume> {
    if (disposed || signal.aborted) return Promise.reject(abortError())
    return new Promise((resolve, reject) => {
      const id = ++sequence, activeWorker = getWorker()
      const abort = () => {
        const item = pending.get(id)
        if (!item || item.aborted) return
        item.aborted = true; item.cleanup(); activeWorker.postMessage({ cancel: id }); reject(abortError())
      }
      const timeout = window.setTimeout(() => {
        const item = pending.get(id)
        if (!item || item.aborted) return
        item.aborted = true; item.cleanup(); activeWorker.postMessage({ cancel: id }); reject(new Error('影像准备超时，请重试'))
      }, 600000)
      const cleanup = () => { window.clearTimeout(timeout); signal.removeEventListener('abort', abort) }
      pending.set(id, { resolve, reject, progress, cleanup, aborted: false })
      signal.addEventListener('abort', abort, { once: true })
      if (signal.aborted) { abort(); pending.delete(id); return }
      idle = false
      try { activeWorker.postMessage({ id, request: workerRequest, options }) }
      catch (cause) { pending.delete(id); cleanup(); reject(cause) }
    })
  }
  async function decode(options: ReturnType<typeof normalizeOptions>, signal: AbortSignal, progress?: Pending['progress']) {
    if (!request.image.dicomFiles) return loadWorker(options, signal, progress)
    const { clearDicomFrameCache, decodeLocalDicom } = await import('./externalDicom')
    clearDicomFrames = clearDicomFrameCache
    const data = await decodeLocalDicom(request.image.dicomFiles, { signal, cacheKey: request.image.cacheKey, ...options })
    if (disposed || signal.aborted) throw abortError()
    if (request.masks.length) {
      const masks = await loadWorker({ ...options, frameIndex: 0 }, signal, progress, { image: request.masks[0]!, masks: request.masks })
      if (masks.dimensions.some((value, axis) => value !== data.dimensions[axis]) ||
        masks.originalDimensions.some((value, axis) => value !== data.originalDimensions[axis]) ||
        masks.spacing.some((value, axis) => Math.abs(value - data.spacing[axis]) > 0.001) ||
        masks.origin.some((value, axis) => Math.abs(value - data.origin[axis]) > 0.01) ||
        masks.direction.some((value, axis) => Math.abs(value - data.direction[axis]) > 0.001)) throw new Error('掩膜与 DICOM 影像空间坐标不一致，已停止叠加')
      data.labels = masks.labels; data.maskLayers = masks.maskLayers
    }
    return data
  }
  async function load(options: ReadingLoadOptions, signal: AbortSignal, progress?: Pending['progress']) {
    if (disposed || signal.aborted) throw abortError()
    const normalized = normalizeOptions(options)
    const key = decodedKey(request, normalized)
    const exactKey = normalized.previewSlice && normalized.mode === 'slice'
      ? decodedKey(request, { ...normalized, previewSlice: false }) : key
    runner.used = Date.now()
    for (const candidate of settings.cacheDecoded === false ? [] : exactKey === key ? [key] : [exactKey, key]) {
      const cached = decoded.get(candidate)
      if (!cached) continue
      storeDecoded(decoded, candidate, cached, MAX_DECODED_BYTES)
      return cloneVolume(cached.volume)
    }
    const data = await decode(normalized, signal, progress)
    if (disposed || signal.aborted) throw abortError()
    const bytes = decodedBytes(data)
    if (settings.cacheDecoded !== false && bytes <= MAX_DECODED_ITEM_BYTES && dependencies.every(dependency => entriesByKey.get(dependency)?.removing === false)) {
      const cacheKey = !data.preview ? exactKey : key
      storeDecoded(decoded, cacheKey, { dependencies, volume: cloneVolume(data), bytes }, MAX_DECODED_BYTES)
    }
    return data
  }
  return {
    load,
    dispose: (options) => {
      if (disposed) return
      if (options?.finishStaging === false) { stop(); return }
      disposed = true; runner.background = true; runner.used = Date.now()
      for (const [id, item] of pending) if (!item.aborted) {
        item.aborted = true; item.cleanup(); worker?.postMessage({ cancel: id }); item.reject(abortError())
      }
      releaseDescriptors()
      if (idle) stop()
      else {
        // Allow an index already being written to finish, with a bounded number of background workers.
        expiry = window.setTimeout(() => stop(), 600000)
        const background = [...runningSessions].filter(item => item.background).sort((a, b) => a.used - b.used)
        while (background.length > 2) background.shift()!.stop()
      }
    },
  }
}

/** Restore the workstation's download-once path and keep subsequent slice I/O local. */
export function createStagedReadingSession(source: VolumeRequest, settings: { cacheDecoded?: boolean } = {}): ReadingSession {
  if (!navigator.storage?.getDirectory || typeof DecompressionStream !== 'function') return createReadingSession(source, settings)
  return createReadingSession({ image: { ...source.image, streamable: false },
    masks: source.masks.map(mask => ({ ...mask, streamable: false })) }, settings)
}

/** Closing a source invalidates only its image/mask caches; selection changes keep them warm. */
export async function releaseReadingSources(sources: VolumeRequest[], retained: VolumeRequest[] = []) {
  const keep = new Set(retained.flatMap(source => [source.image, ...source.masks]).map(identity))
  if (sources.some(source => source.image.dicomFiles?.length)) clearDicomFrames?.()
  const targets = new Set<Entry>()
  for (const source of sources) for (const descriptor of [source.image, ...source.masks]) {
    try { const id = identity(descriptor); const entry = entries.get(id); if (entry && !keep.has(id)) targets.add(entry) } catch { /* Missing descriptors have no cached data. */ }
  }
  const keys = new Set([...targets].map(entry => entry.key))
  // Stop writers before deleting their directory, including workers queued for the budget lock.
  for (const runner of [...runningSessions]) if (runner.background && runner.dependencies.some(key => keys.has(key))) runner.stop()
  removeDecoded(keys)
  await Promise.all([...targets].map(async entry => {
    entry.removing = true
    if (!entry.count) await erase(entry)
  }))
  await Promise.all([...erasing.values()])
}

/** Called when clearing the local workspace or ending the login session. */
export async function clearReadingDataCache() {
  clearDicomFrames?.()
  const targets = [...entriesByKey.values()]
  for (const runner of [...runningSessions]) runner.stop()
  decoded.clear()
  entries.clear(); entriesByKey.clear()
  await Promise.all(targets.map(entry => releaseNiftiFile(entry.key).catch(() => undefined)))
  await Promise.all([...erasing.values()])
}

/** One-off callers release workers; bounded session caches remain reusable until explicitly closed. */
export async function loadReadingVolume(request: VolumeRequest, signal: AbortSignal, options: ReadingLoadOptions = {}) {
  const session = createReadingSession(request)
  try { return await session.load(options, signal) } finally { session.dispose() }
}
