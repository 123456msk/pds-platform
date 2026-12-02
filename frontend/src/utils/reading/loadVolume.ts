import type { ReadingFile, ReadingLoadOptions, ReadingVolume, VolumeRequest } from './types'
import { cleanupStaleNiftiFiles, READING_CACHE_IDLE_MS, READING_CACHE_MAX_BYTES, READING_CACHE_MAX_FILES, holdReadingVolume, releaseNiftiFile, supportsIndexedNiftiCache, touchNiftiFile } from './niftiCache'
import { IndexedNiftiUnavailable } from './indexedNiftiStore'
import { DEFAULT_PIXEL_BUDGET, DEFAULT_TEXTURE_DIMENSION } from './volumeBudget'

type Entry = {
  identity: string; key: string; scope: string; examination?: string
  count: number; bytes: number; stagedBytes: number; indexBytes: number; used: number; removing: boolean
  indexedStaging?: boolean
  localIndexed?: boolean
  keepWhileExamOpen?: boolean
  lease?: { controller: AbortController; released: Promise<void> }
  leaseRelease?: Promise<void>
}
const fileIds = new WeakMap<File, string>()
const entries = new Map<string, Entry>(), entriesByKey = new Map<string, Entry>()
const erasing = new Map<string, Promise<void>>()
const MAX_DECODED_BYTES = 128 * 1024 * 1024
const MAX_DECODED_ITEM_BYTES = 48 * 1024 * 1024
type Decoded = { dependencies: string[]; volume: ReadingVolume; bytes: number }
const decoded = new Map<string, Decoded>()
const runningSessions = new Set<{ stop(): void; scope: string; background: boolean; used: number; dependencies: string[] }>()
let cacheScope = ''
let currentExamination: string | undefined
let lastDiskSweep = -Infinity
export function setReadingCacheScope(scope: string) {
  cacheScope = scope
  if (scope) maintainReadingCache()
}
export function getReadingCacheScope() { return cacheScope || undefined }
let sequence = 0
let clearDicomFrames: (() => void) | undefined
const abortError = () => new DOMException('Cancelled', 'AbortError')
const localUrl = (value: string) => {
  const url = new URL(value, window.location.origin)
  if (url.origin !== window.location.origin || !url.pathname.startsWith('/api/')) throw new Error('影像地址必须来自当前平台')
  return url.href
}
function transientKey() {
  // Ordinary LAN HTTP can read server slices without secure-context APIs.
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
}
function fileIdentity(file: File) {
  if (!fileIds.has(file)) fileIds.set(file, transientKey())
  return fileIds.get(file)!
}
const examinationOf = (path: string) => path.match(/^\/api\/examinations\/(\d+)\//)?.[1]
const resultVolumeEndpoint = (path: string) => /^\/api\/analysis-jobs\/\d+\/artifacts\/[^/]+$/.test(path)
  || /^\/api\/examinations\/\d+\/reading\/jobs\/\d+\/[^/]+\/(?:image|wg|pz|tz)$/.test(path)
const wholeVolumeEndpoint = (path: string) => resultVolumeEndpoint(path)
  || (Boolean(examinationOf(path)) && /\/(?:model-input|hotspots\/regional\/volumes\/[^/]+)$/.test(path))
function identity(descriptor: ReadingFile) {
  if (descriptor.dicomFiles?.length) return JSON.stringify([cacheScope, 'dicom', descriptor.dicomFiles.map(fileIdentity)])
  if (descriptor.file) return JSON.stringify([cacheScope, 'file', fileIdentity(descriptor.file)])
  if (descriptor.url) {
    const url = new URL(localUrl(descriptor.url))
    const exam = examinationOf(url.pathname)
    const immutable = descriptor.content_id && /^[a-f0-9]{64}$/i.test(descriptor.content_id)
    // The live model-input URL also carries a server file version. A sidecar
    // content hash alone can lag a replacement at that endpoint.
    const sameContent = immutable && exam && !url.pathname.endsWith('/model-input')
    return JSON.stringify([cacheScope, sameContent ? exam : url.href, descriptor.content_id])
  }
  throw new Error('缺少影像文件')
}
export function remoteViewKey(descriptor: ReadingFile) {
  return cacheScope && descriptor.url && hasRemoteVersion(descriptor) ? identity(descriptor) : ''
}
const hasRemoteVersion = (descriptor: ReadingFile) =>
  Boolean(descriptor.content_id || (descriptor.url && /[?&](?:v|revision)=[^&]+/.test(descriptor.url)))
export function stagedReadingCacheKey(descriptor: ReadingFile) {
  if (!descriptor.url || !cacheScope || !hasRemoteVersion(descriptor)) return undefined
  const entry = entries.get(identity(descriptor))
  return entry?.stagedBytes && !entry.removing && !entry.indexedStaging ? entry.key : undefined
}
function acquire(descriptor: ReadingFile, examinationId?: number): ReadingFile {
  const id = identity(descriptor)
  const url = descriptor.url ? localUrl(descriptor.url) : undefined
  const pathname = url ? new URL(url).pathname : ''
  const localIndexed = !!descriptor.file && !descriptor.dicomFiles?.length && supportsIndexedNiftiCache()
  const indexedStaging = descriptor.indexedStaging || localIndexed
  // Artifact URLs contain the analysis job ID. Their catalogue supplies the case.
  const examination = examinationOf(pathname) ?? (examinationId && resultVolumeEndpoint(pathname) ? String(examinationId) : undefined)
  let entry = entries.get(id)
  if (!entry || entry.removing) {
    const versioned = url && cacheScope && (navigator.locks || supportsIndexedNiftiCache()) && hasRemoteVersion(descriptor)
    entry = { identity: id, key: versioned ? `reading:${id}` : `reading-${transientKey()}`, scope: cacheScope,
      examination, count: 0, bytes: 0, stagedBytes: 0, indexBytes: 0, used: Date.now(), removing: false }
    entries.set(id, entry); entriesByKey.set(entry.key, entry)
  }
  entry.examination ??= examination
  if (indexedStaging) entry.indexedStaging = true
  if (localIndexed) entry.localIndexed = true
  if ((descriptor.streamable === false || descriptor.indexedStaging) && wholeVolumeEndpoint(pathname)) entry.keepWhileExamOpen = true
  entry.count++; entry.used = Date.now()
  retainVolume(entry)
  return { streamable: descriptor.streamable, indexedStaging, file: descriptor.file, url,
    dicomFiles: descriptor.dicomFiles ? Array.from(descriptor.dicomFiles) : undefined, cacheKey: entry.key,
    cacheScope: descriptor.url || localIndexed ? cacheScope : undefined }
}
function retainVolume(entry: Entry) {
  const openCase = currentExamination && entry.examination === currentExamination && entry.keepWhileExamOpen
  if (entry.lease || (!openCase && !(entry.localIndexed && entry.count))) return
  if (!entry.indexedStaging && (!navigator.storage?.getDirectory || !navigator.locks)) return
  const controller = new AbortController()
  const released = holdReadingVolume(entry.key, controller.signal, entry.indexedStaging).catch(() => undefined)
  entry.lease = { controller, released }
}
async function releaseVolumeLease(entry: Entry, keepWarm = false) {
  const lease = entry.lease
  if (!lease) { await entry.leaseRelease; return }
  entry.lease = undefined
  const releasing = (async () => {
    if (keepWarm && entry.stagedBytes) await touchNiftiFile(entry.key, entry.indexedStaging).catch(() => undefined)
    lease.controller.abort()
    await lease.released
  })()
  // A quick source switch can acquire another lease while the old one is still
  // touching its timestamp. Explicit removal must wait for every pending release.
  const pending = Promise.all([entry.leaseRelease, releasing]).then(() => undefined)
  entry.leaseRelease = pending
  try { await pending }
  finally { if (entry.leaseRelease === pending) entry.leaseRelease = undefined }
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
    await releaseVolumeLease(entry)
    await releaseNiftiFile(entry.key, entry.indexedStaging).catch(() => undefined)
  })().finally(() => erasing.delete(entry.key))
  erasing.set(entry.key, task)
  return task
}
function trimIdleEntries() {
  const now = Date.now()
  const idle = [...entries.values()].filter(entry => !entry.count).sort((a, b) => a.used - b.used)
  let bytes = idle.reduce((sum, entry) => sum + entry.bytes, 0), count = idle.length
  for (const entry of idle) {
    const overBudget = bytes > READING_CACHE_MAX_BYTES || count > READING_CACHE_MAX_FILES
    const stillViewing = Boolean(currentExamination && entry.examination === currentExamination)
    if ((stillViewing && entry.keepWhileExamOpen) || (!overBudget && (stillViewing || now - entry.used < READING_CACHE_IDLE_MS))) continue
    bytes -= entry.bytes; count--; void erase(entry)
  }
}
export function setReadingCacheExamination(examination?: string) {
  if (examination === currentExamination) return
  const previous = currentExamination, now = Date.now()
  currentExamination = examination
  // Moving between two views of the same examination keeps one idle lifetime.
  for (const entry of entries.values()) {
    if (previous && entry.examination === previous) {
      entry.used = now
      void releaseVolumeLease(entry, true)
    } else {
      retainVolume(entry)
    }
  }
  maintainReadingCache()
}
export function maintainReadingCache() {
  trimIdleEntries()
  const now = Date.now()
  if ((!navigator.storage?.getDirectory && !supportsIndexedNiftiCache()) || now - lastDiskSweep < 60000) return
  lastDiskSweep = now
  void cleanupStaleNiftiFiles().catch(() => undefined)
}
function release(descriptor: ReadingFile) {
  const entry = entriesByKey.get(descriptor.cacheKey!)
  if (!entry) return
  entry.count = Math.max(0, entry.count - 1); entry.used = Date.now()
  if (!entry.count && entry.removing) void erase(entry)
  else {
    if (!entry.count && entry.localIndexed) void releaseVolumeLease(entry, true)
    else if (!entry.count && entry.stagedBytes) void touchNiftiFile(entry.key, entry.indexedStaging).catch(() => undefined)
    maintainReadingCache()
  }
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
  const location = (file: ReadingFile) => file.indexedStaging ? 'indexed' : file.streamable ? 'remote' : 'local'
  return JSON.stringify([[request.image.cacheKey, location(request.image)],
    request.masks.map(mask => [mask.zone, mask.id, mask.cacheKey, location(mask)]), options])
}
function normalizeOptions(options: ReadingLoadOptions) {
  return { mode: options.mode ?? 'volume', frameIndex: options.frameIndex ?? 0, previewSlice: options.previewSlice ?? false,
    maxPixelBytes: options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, maxTextureDimension: options.maxTextureDimension ?? DEFAULT_TEXTURE_DIMENSION,
    sliceIndex: options.sliceIndex, sliceAxis: options.sliceAxis ?? 2, nativeSliceIfPreview: options.nativeSliceIfPreview ?? false }
}

export interface ReadingSession {
  readonly readsRemotePlanes: boolean
  load(options: ReadingLoadOptions, signal: AbortSignal, progress?: (value: { loaded: number; total?: number }) => void): Promise<ReadingVolume>
  dispose(options?: { finishStaging?: boolean }): void
}
type Pending = {
  resolve(value: ReadingVolume): void; reject(error: Error): void; progress?: (value: { loaded: number; total?: number }) => void
  cleanup(): void; aborted: boolean
}
type WorkerReply = { id?: number; idle?: boolean; cancelled?: boolean; volume?: ReadingVolume; error?: string; indexedUnavailable?: boolean; remoteFallback?: boolean;
  cacheKey?: string; progress?: { loaded: number; total?: number }; prepared?: { cacheKey: string; size: number }; indexed?: { cacheKey: string; size: number } }

/** One worker lives across slice changes; superseding a request never kills shared gzip staging. */
export function createReadingSession(source: VolumeRequest, settings: { cacheDecoded?: boolean } = {}): ReadingSession {
  const acquired: ReadingFile[] = []
  let request: VolumeRequest
  try {
    const image = acquire(source.image, source.examination_id); acquired.push(image)
    const masks = source.masks.map(mask => { const descriptor = acquire(mask, source.examination_id); acquired.push(descriptor); return { ...descriptor, zone: mask.zone, id: mask.id } })
    request = { image, masks }
  } catch (error) { acquired.forEach(release); throw error }
  const dependencies = acquired.map(descriptor => descriptor.cacheKey!)
  const pending = new Map<number, Pending>()
  const progressByFile = new Map<string, { loaded: number; total?: number }>()
  const usesRemotePlanes = acquired.some(file => file.streamable && !file.indexedStaging && file.url && !file.file && !file.dicomFiles?.length)
  let remoteFallback = false
  let disposed = false, released = false, worker: Worker | undefined, idle = true, expiry = 0
  const runner = { stop: () => stop(), scope: cacheScope, background: false, used: Date.now(), dependencies }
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
      if (data.remoteFallback) { remoteFallback = true; return }
      if (data.progress || data.prepared || data.indexed) {
        const key = data.indexed?.cacheKey ?? data.prepared?.cacheKey ?? data.cacheKey, entry = key ? entriesByKey.get(key) : undefined
        if (entry) {
          if (data.indexed) entry.indexBytes = Math.max(entry.indexBytes, data.indexed.size)
          else if (!data.prepared || data.prepared.size > 0) entry.stagedBytes = data.prepared?.size ?? data.progress!.loaded
          entry.bytes = entry.stagedBytes + entry.indexBytes; entry.used = Date.now(); trimIdleEntries()
          if (data.prepared || data.indexed) maintainReadingCache()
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
        item.reject(data.indexedUnavailable ? new IndexedNiftiUnavailable(data.error)
          : new Error(data.error === 'SESSION_EXPIRED' ? '登录已过期，请重新登录' : data.error))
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
    if (settings.cacheDecoded !== false && !remoteFallback && bytes <= MAX_DECODED_ITEM_BYTES && dependencies.every(dependency => entriesByKey.get(dependency)?.removing === false)) {
      const cacheKey = !data.preview ? exactKey : key
      storeDecoded(decoded, cacheKey, { dependencies, volume: cloneVolume(data), bytes }, MAX_DECODED_BYTES)
    }
    return data
  }
  return {
    get readsRemotePlanes() { return usesRemotePlanes || remoteFallback },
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
        while (background.length > 2) {
          // Keep the older worker for a volume when a newer one is queued
          // behind the same staging lock after a quick switch.
          const duplicate = background.findIndex((item, index) => index > 0 &&
            background.slice(0, index).some(older => item.dependencies.every(key => older.dependencies.includes(key))))
          background.splice(duplicate < 0 ? 0 : duplicate, 1)[0]!.stop()
        }
      }
    },
  }
}

/** Restore the workstation's download-once path and keep subsequent slice I/O local. */
export function createStagedReadingSession(source: VolumeRequest, settings: { cacheDecoded?: boolean } = {}): ReadingSession {
  if (cacheScope && supportsIndexedNiftiCache()) {
    const stage = <T extends ReadingFile>(file: T): T => file.url && !file.file && !file.dicomFiles?.length
      && hasRemoteVersion(file) && wholeVolumeEndpoint(new URL(localUrl(file.url)).pathname)
      ? { ...file, indexedStaging: true } : file
    return createReadingSession({ ...source, image: stage(source.image), masks: source.masks.map(stage) }, settings)
  }
  if (!navigator.storage?.getDirectory || typeof DecompressionStream !== 'function') return createReadingSession(source, settings)
  return createReadingSession({ ...source, image: { ...source.image, streamable: false },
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
export async function clearReadingDataCache(endedScope?: string) {
  if (!cacheScope || endedScope === undefined || endedScope === cacheScope) clearDicomFrames?.()
  const targets = [...entriesByKey.values()].filter(entry => endedScope === undefined || entry.scope === endedScope)
  for (const runner of [...runningSessions]) if (endedScope === undefined || runner.scope === endedScope) runner.stop()
  removeDecoded(new Set(targets.map(entry => entry.key)))
  for (const entry of targets) {
    if (entries.get(entry.identity) === entry) entries.delete(entry.identity)
    entriesByKey.delete(entry.key)
  }
  await Promise.all(targets.map(async entry => {
    await releaseVolumeLease(entry)
    await releaseNiftiFile(entry.key, entry.indexedStaging).catch(() => undefined)
  }))
  await Promise.all(targets.map(entry => erasing.get(entry.key)))
  if (endedScope) await cleanupStaleNiftiFiles(endedScope).catch(() => undefined)
}

/** One-off callers release workers; bounded session caches remain reusable until explicitly closed. */
export async function loadReadingVolume(request: VolumeRequest, signal: AbortSignal, options: ReadingLoadOptions = {}) {
  const session = createReadingSession(request)
  try { return await session.load(options, signal) } finally { session.dispose() }
}
