import type { ReadingSource } from '../../api/reading'
import { randomId } from '../randomId'
import { EXTERNAL_CACHE_NAMESPACE } from './externalZip'
import { inheritLocalFileAccess } from './localFileAccess'
import { getReadingCacheScope } from './loadVolume'

export interface ExternalImportProgress { completed: number; total: number; message: string }
export interface ExternalImportOptions {
  signal?: AbortSignal
  onProgress?: (progress: ExternalImportProgress) => void
}
export interface ExternalImportResult { sources: ReadingSource[]; warnings: string[]; workspace?: { displayStates: Record<string, unknown> } }
const filePaths = new WeakMap<File, string>()
const currentDirectories = new Set<string>()
let expiredCleanup: Promise<void> | undefined
async function cacheRoot() { return (await navigator.storage.getDirectory()).getDirectoryHandle(EXTERNAL_CACHE_NAMESPACE, { create: true }) }
async function removeDirectory(name: string) {
  if (!/^\d+-[\da-f-]+$/i.test(name)) return
  if (typeof indexedDB !== 'undefined') {
    const { clearTransientIndexedBlobs } = await import('./indexedNiftiStore')
    await clearTransientIndexedBlobs(name).catch(() => undefined)
  }
  if (typeof navigator.storage?.getDirectory !== 'function') return
  try { await (await cacheRoot()).removeEntry(name, { recursive: true }) } catch { /* Already removed, or OPFS unavailable. */ }
}
async function cleanupExpired() {
  if (typeof navigator.storage?.getDirectory !== 'function') return
  try {
    const root = await cacheRoot()
    const entries = (root as unknown as { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()
    for await (const [name, handle] of entries) if (handle.kind === 'directory' && Number(name.split('-')[0]) < Date.now() - 86400000) await removeDirectory(name)
  } catch { /* Raw local files do not require OPFS. */ }
}
async function cleanupUnused(directory: string, paths: Set<string>) {
  if (typeof navigator.storage?.getDirectory !== 'function') { currentDirectories.delete(directory); return }
  try {
    const root = await cacheRoot(), child = await root.getDirectoryHandle(directory)
    const entries = (child as unknown as { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()
    for await (const [name, handle] of entries) if (handle.kind === 'file' && !paths.has(`${directory}/${name}`)) await child.removeEntry(name)
    if (!paths.size) { await root.removeEntry(directory); currentDirectories.delete(directory) }
  } catch { if (!paths.size) currentDirectories.delete(directory) }
}
export async function disposeExternalImages(sources: ReadingSource[]) {
  for (const source of sources) for (const file of [source.image.file, ...(source.image.dicomFiles || []), ...source.masks.map(mask => mask.file)]) {
    if (!file) continue
    const path = filePaths.get(file)
    if (!path) continue
    filePaths.delete(file)
    try {
      const [directory, name] = path.split('/')
      const root = await cacheRoot(), child = await root.getDirectoryHandle(directory!)
      await child.removeEntry(name!)
      try { await root.removeEntry(directory!); currentDirectories.delete(directory!) } catch { /* Other sources still use this directory. */ }
    } catch { /* Already removed. */ }
  }
}
export async function clearExternalImportCache(after: Promise<unknown>) {
  const names = [...currentDirectories]; currentDirectories.clear()
  await after
  await Promise.all(names.map(removeDirectory))
}

/** Local-only catalogue: File references are retained in memory, never uploaded. */
export async function prepareExternalImages(files: File[], options: ExternalImportOptions = {}): Promise<ExternalImportResult> {
  const cacheScope = getReadingCacheScope() || undefined
  expiredCleanup ||= cleanupExpired()
  await expiredCleanup
  return new Promise((resolve, reject) => {
    if (!files.length) { resolve({ sources: [], warnings: [] }); return }
    const worker = new Worker(new URL('./externalImport.worker.ts', import.meta.url), { type: 'module' })
    const cacheDirectory = `${Date.now()}-${randomId()}`
    currentDirectories.add(cacheDirectory)
    const dispose = () => { worker.terminate(); options.signal?.removeEventListener('abort', abort) }
    const abort = () => { dispose(); void removeDirectory(cacheDirectory); currentDirectories.delete(cacheDirectory); reject(new DOMException('Cancelled', 'AbortError')) }
    if (options.signal?.aborted) { abort(); return }
    options.signal?.addEventListener('abort', abort, { once: true })
    worker.onmessage = async ({ data }: MessageEvent<{ progress?: ExternalImportProgress; result?: ExternalImportResult; error?: string; cacheRecords?: { file: File; path: string }[]; inputRecords?: {file:File;index:number}[] }>) => {
      if (data.progress) { options.onProgress?.(data.progress); return }
      dispose()
      if (data.error) { void removeDirectory(cacheDirectory); currentDirectories.delete(cacheDirectory); reject(new Error(data.error)) }
      else {
        for (const record of data.inputRecords || []) if (files[record.index]) inheritLocalFileAccess(files[record.index]!, record.file)
        if(data.result?.workspace){
          try{
            const {externalGeometry}=await import('./externalMasks')
            for(const source of data.result.sources){
              const image=await externalGeometry(source)
              for(const mask of source.masks){
                const geometry=await externalGeometry({...source,image:mask,masks:[]})
                if(!image.verified||!geometry.verified||geometry.dimensions.some((n,a)=>n!==image.dimensions[a])||geometry.spacing.some((n,a)=>Math.abs(n-image.spacing[a])>.001)||geometry.origin.some((n,a)=>Math.abs(n-image.origin[a])>.01)||geometry.direction.some((n,a)=>Math.abs(n-image.direction[a])>.001))throw new Error(`${mask.label} 与影像空间不一致或无法验证，工作区未导入`)
              }
            }
            if(options.signal?.aborted)throw new DOMException('Cancelled','AbortError')
          }catch(error){void removeDirectory(cacheDirectory);currentDirectories.delete(cacheDirectory);reject(error);return}
        }
        const used = new Set((data.result?.sources || []).flatMap(source => [source.image.file, ...(source.image.dicomFiles || []), ...source.masks.map(mask=>mask.file)]))
        const paths = new Set<string>()
        for (const record of data.cacheRecords || []) if (used.has(record.file)) { filePaths.set(record.file, record.path); paths.add(record.path) }
        await cleanupUnused(cacheDirectory, paths)
        resolve(data.result || { sources: [], warnings: ['未找到可读取的影像'] })
      }
    }
    worker.onerror = event => { dispose(); void removeDirectory(cacheDirectory); currentDirectories.delete(cacheDirectory); reject(new Error(event.message || '本地影像扫描启动失败')) }
    try { worker.postMessage({ files, cacheDirectory, cacheScope }) } catch (error) { dispose(); void removeDirectory(cacheDirectory); currentDirectories.delete(cacheDirectory); reject(error) }
  })
}
