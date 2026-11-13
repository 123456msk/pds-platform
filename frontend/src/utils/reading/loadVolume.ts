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
const decoded = new Map<string, { dependencies: string[]; volume: ReadingVolume; bytes: number }>()
const runningSessions = new Set<{ stop(): void; background: boolean; used: number; dependencies: string[] }>()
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
  if (descriptor.url) return localUrl(descriptor.url)
  throw new Error('缺少影像文件')
}
function acquire(descriptor: ReadingFile): ReadingFile {
  const id = identity(descriptor)
  let entry = entries.get(id)
  if (!entry || entry.removing) {
    entry = { identity: id, key: `reading-${crypto.randomUUID()}`, count: 0, bytes: 0, stagedBytes: 0, indexBytes: 0, used: Date.now(), removing: false }
    entries.set(id, entry); entriesByKey.set(entry.key, entry)
  }
  entry.count++; entry.used = Date.now()
  return { file: descriptor.file, url: descriptor.url ? localUrl(descriptor.url) : undefined,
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
  // Cornerstone destroys shared voxel buffers with fill(0); cached baselines must own their arrays.
  return { ...data, pixels: data.pixels.slice(), labels: data.labels?.slice(), maskLayers: data.maskLayers?.map(layer => ({ id: layer.id, pixels: layer.pixels.slice() })) }
}
function cacheDecoded(key: string, dependencies: string[], data: ReadingVolume) {
  const bytes = data.pixels.byteLength + (data.labels?.byteLength ?? 0) + (data.maskLayers?.reduce((sum, layer) => sum + layer.pixels.byteLength, 0) ?? 0)
  if (bytes > MAX_DECODED_ITEM_BYTES || dependencies.some(dependency => !entriesByKey.has(dependency) || entriesByKey.get(dependency)!.removing)) return
  decoded.delete(key); decoded.set(key, { dependencies, volume: cloneVolume(data), bytes })
  let total = [...decoded.values()].reduce((sum, item) => sum + item.bytes, 0)
  for (const [oldKey, item] of decoded) {
    if (total <= MAX_DECODED_BYTES) break
    total -= item.bytes; decoded.delete(oldKey)
  }
}
function decodedKey(request: VolumeRequest, options: ReadingLoadOptions) {
  return JSON.stringify([request.image.cacheKey, request.masks.map(mask => [mask.zone, mask.id, mask.cacheKey]), options])
}

export interface ReadingSession {
  load(options: ReadingLoadOptions, signal: AbortSignal, progress?: (value: { loaded: number; total?: number }) => void): Promise<ReadingVolume>
  dispose(): void
}
type Pending = {
  resolve(value: ReadingVolume): void; reject(error: Error): void; progress?: (value: { loaded: number; total?: number }) => void
  cleanup(): void; aborted: boolean; key: string
}
type WorkerReply = { id?: number; idle?: boolean; cancelled?: boolean; volume?: ReadingVolume; error?: string;
  cacheKey?: string; progress?: { loaded: number; total?: number }; prepared?: { cacheKey: string; size: number }; indexed?: { cacheKey: string; size: number } }

/** One worker lives across slice changes; superseding a request never kills shared gzip staging. */
export function createReadingSession(source: VolumeRequest): ReadingSession {
  const acquired: ReadingFile[] = []
  let request: VolumeRequest
  try {
    const image = acquire(source.image); acquired.push(image)
    const masks = source.masks.map(mask => { const descriptor = acquire(mask); acquired.push(descriptor); return { ...descriptor, zone: mask.zone, id: mask.id } })
    request = { image, masks }
  } catch (error) { acquired.forEach(release); throw error }
  const dependencies = acquired.map(descriptor => descriptor.cacheKey!)
  const pending = new Map<number, Pending>()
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
          if (data.indexed) entry.indexBytes = data.indexed.size
          else entry.stagedBytes = data.prepared?.size ?? data.progress!.loaded
          entry.bytes = entry.stagedBytes + entry.indexBytes; entry.used = Date.now(); trimDiskCache()
        }
        if (data.progress) for (const item of pending.values()) if (!item.aborted) item.progress?.(data.progress)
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
      } else if (data.volume) {
        cacheDecoded(item.key, dependencies, data.volume); item.resolve(data.volume)
      } else item.reject(new Error('影像解码未返回有效数据'))
    }
    worker.onerror = event => stop(new Error(event.message || '影像解码器启动失败'))
    return worker
  }
  function loadWorker(options: ReadingLoadOptions, signal: AbortSignal, progress: Pending['progress'], key: string, workerRequest = request): Promise<ReadingVolume> {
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
      pending.set(id, { resolve, reject, progress, cleanup, aborted: false, key })
      signal.addEventListener('abort', abort, { once: true })
      if (signal.aborted) { abort(); pending.delete(id); return }
      idle = false
      try { activeWorker.postMessage({ id, request: workerRequest, options }) }
      catch (cause) { pending.delete(id); cleanup(); reject(cause) }
    })
  }
  return {
    load: (options, signal, progress) => {
      if (disposed || signal.aborted) return Promise.reject(abortError())
      const normalized = { mode: options.mode ?? 'volume', frameIndex: options.frameIndex ?? 0,
        maxPixelBytes: options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, maxTextureDimension: options.maxTextureDimension ?? DEFAULT_TEXTURE_DIMENSION,
        sliceIndex: options.sliceIndex, sliceAxis: options.sliceAxis ?? 2, nativeSliceIfPreview: options.nativeSliceIfPreview ?? false }
      const key = decodedKey(request, normalized), cached = decoded.get(key)
      runner.used = Date.now()
      if (cached) { decoded.delete(key); decoded.set(key, cached); return Promise.resolve(cloneVolume(cached.volume)) }
      if (request.image.dicomFiles) return import('./externalDicom').then(module => {
        clearDicomFrames = module.clearDicomFrameCache
        return module.decodeLocalDicom(request.image.dicomFiles!, { signal, cacheKey:request.image.cacheKey, ...normalized })
      }).then(async data => {
        if (disposed || signal.aborted) throw abortError()
        if (request.masks.length) {
          const masks = await loadWorker({ ...normalized, frameIndex: 0 }, signal, progress, `masks:${key}`, { image: request.masks[0]!, masks: request.masks })
          if (masks.dimensions.some((value, axis) => value !== data.dimensions[axis]) ||
            masks.originalDimensions.some((value, axis) => value !== data.originalDimensions[axis]) ||
            masks.spacing.some((value, axis) => Math.abs(value - data.spacing[axis]) > 0.001) ||
            masks.origin.some((value, axis) => Math.abs(value - data.origin[axis]) > 0.01) ||
            masks.direction.some((value, axis) => Math.abs(value - data.direction[axis]) > 0.001)) throw new Error('掩膜与 DICOM 影像空间坐标不一致，已停止叠加')
          data.labels = masks.labels; data.maskLayers = masks.maskLayers
        }
        cacheDecoded(key, dependencies, data); return data
      })
      return loadWorker(normalized, signal, progress, key)
    },
    dispose: () => {
      if (disposed) return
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

/** Closing a source invalidates only its image/mask caches; selection changes keep them warm. */
export async function releaseReadingSources(sources: VolumeRequest[]) {
  if (sources.some(source => source.image.dicomFiles?.length)) clearDicomFrames?.()
  const targets = new Set<Entry>()
  for (const source of sources) for (const descriptor of [source.image, ...source.masks]) {
    try { const entry = entries.get(identity(descriptor)); if (entry) targets.add(entry) } catch { /* Missing descriptors have no cached data. */ }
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
