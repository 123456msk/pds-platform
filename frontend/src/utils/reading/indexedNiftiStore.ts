import { randomId } from '../randomId'
import type { NiftiReader } from './remoteNifti'

const NAME = 'pds-reading-indexed-nifti-v1'
const CHUNK_BYTES = 2 * 1024 * 1024
const CHUNK_CACHE_COUNT = 8
const LEASE_MS = 3 * 60 * 1000
const REFRESH_MS = 30 * 1000
const WRITER_LEASE_MS = 60 * 1000
const WRITER_REFRESH_MS = 15 * 1000
const TOUCH_MS = 60 * 1000
const ENDED_SCOPE_MS = 24 * 60 * 60 * 1000
const CANCELLED = () => new DOMException('Cancelled', 'AbortError')
type FileRecord = { key: string; generation: string; scope?: string; parentKey?: string; size: number; updated: number; ready: boolean }
type Hold = { key: string; token: string; expires: number }
type IndexedStream = { stream: ReadableStream<Uint8Array>; total?: number }
type PrepareOptions = { parentKey?: string; validate?: (header: Uint8Array, size: number) => void }
type CleanupOptions = { idleMs: number; maxBytes: number; maxFiles: number; endedScope?: string }
let database: Promise<IDBDatabase> | undefined

export class IndexedNiftiUnavailable extends Error {
  constructor(cause?: unknown) {
    const quota = cause instanceof DOMException && cause.name === 'QuotaExceededError'
    super(typeof cause === 'string' ? cause : quota ? '浏览器本地影像缓存空间不足' : '浏览器本地影像缓存不可用', { cause })
    this.name = 'IndexedNiftiUnavailable'
  }
}

function openDatabase() {
  if (!database) {
    database = new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(NAME, 1)
      request.onupgradeneeded = () => {
        const db = request.result
        const files = db.createObjectStore('files', { keyPath: 'key' })
        files.createIndex('scope', 'scope')
        files.createIndex('parentKey', 'parentKey')
        db.createObjectStore('chunks')
        db.createObjectStore('holds', { keyPath: ['key', 'token'] })
        db.createObjectStore('endedScopes', { keyPath: 'scope' })
      }
      let blocked = false
      request.onblocked = () => { blocked = true; reject(new Error('浏览器本地影像缓存被占用')) }
      request.onerror = () => reject(request.error)
      request.onsuccess = () => {
        const db = request.result
        if (blocked) { db.close(); return }
        db.onclose = () => { database = undefined }
        db.onversionchange = () => { db.close(); database = undefined }
        resolve(db)
      }
    }).catch(cause => { database = undefined; throw new IndexedNiftiUnavailable(cause) })
  }
  return database
}

function result<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(new IndexedNiftiUnavailable(request.error))
  })
}

async function transaction<T>(stores: string[], mode: IDBTransactionMode, work: (tx: IDBTransaction) => Promise<T>): Promise<T> {
  const db = await openDatabase()
  let tx: IDBTransaction
  try { tx = db.transaction(stores, mode, { durability: 'relaxed' }) }
  catch (cause) { throw new IndexedNiftiUnavailable(cause) }
  const done = new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve()
    tx.onabort = () => reject(new IndexedNiftiUnavailable(tx.error))
  })
  try {
    const [value] = await Promise.all([work(tx), done])
    return value
  } catch (cause) {
    try { tx.abort() } catch { /* The transaction already ended. */ }
    if (cause instanceof DOMException && cause.name !== 'AbortError') throw new IndexedNiftiUnavailable(cause)
    throw cause
  }
}

const filesIn = (tx: IDBTransaction) => tx.objectStore('files')
const readFile = (tx: IDBTransaction, key: string) => result<FileRecord | undefined>(filesIn(tx).get(key))
const chunkKeys = (key: string) => IDBKeyRange.bound([key, 0], [key, Number.MAX_SAFE_INTEGER])
const holdKeys = (key: string) => IDBKeyRange.bound([key, ''], [key, '\uffff'])

function reader(record: FileRecord): NiftiReader {
  const { key, generation, size } = record
  // Blob handles are lazy. A sagittal brick or small axial slice can read just
  // its byte range without unmarshalling a multi-MiB chunk into JavaScript.
  const cache = new Map<number, Promise<Blob>>()
  function getChunk(index: number) {
    let pending = cache.get(index)
    if (!pending) {
      pending = transaction(['files', 'chunks'], 'readonly', async tx => {
        const [current, chunk] = await Promise.all([
          readFile(tx, key), result<Blob | undefined>(tx.objectStore('chunks').get([key, index])),
        ])
        if (!current?.ready || current.generation !== generation || !chunk) throw new IndexedNiftiUnavailable()
        return chunk
      }).catch(cause => { cache.delete(index); throw cause })
    }
    cache.delete(index); cache.set(index, pending)
    if (cache.size > CHUNK_CACHE_COUNT) cache.delete(cache.keys().next().value!)
    return pending
  }
  return { size, slice: (start, end) => ({ arrayBuffer: async () => {
    start = Math.max(0, Math.min(size, start)); end = Math.max(start, Math.min(size, end))
    const buffer = new Uint8Array(end - start)
    for (let offset = start; offset < end;) {
      const index = Math.floor(offset / CHUNK_BYTES), relative = offset % CHUNK_BYTES
      const length = Math.min(end - offset, CHUNK_BYTES - relative)
      const chunk = await getChunk(index)
      try {
        const bytes = await chunk.slice(relative, relative + length).arrayBuffer()
        if (bytes.byteLength !== length) throw new IndexedNiftiUnavailable()
        buffer.set(new Uint8Array(bytes), offset - start)
      } catch (cause) { throw cause instanceof IndexedNiftiUnavailable ? cause : new IndexedNiftiUnavailable(cause) }
      offset += length
    }
    return buffer.buffer
  } }) }
}

function validateNifti(header: Uint8Array, size: number) {
  if (header.byteLength >= 348) {
    const view = new DataView(header.buffer, header.byteOffset, header.byteLength)
    const bytes = [view.getUint32(0, true), view.getUint32(0, false)]
    if ((size >= 352 && bytes.includes(348) && header[344] === 110 && header[345] === 43 && header[346] === 49) ||
        (size >= 544 && bytes.includes(540) && header[4] === 110 && header[5] === 43 && header[6] === 50)) return
  }
  throw new Error('解压结果不是有效的 NIfTI 影像')
}

function claim(key: string, scope: string | undefined, generation: string, parentKey?: string) {
  return transaction(['files', 'chunks', 'endedScopes'], 'readwrite', async tx => {
    if (scope && await result(tx.objectStore('endedScopes').get(scope))) throw CANCELLED()
    if (parentKey) {
      const parent = await readFile(tx, parentKey)
      if (!parent?.ready || parent.scope !== scope) throw new IndexedNiftiUnavailable()
    }
    const current = await readFile(tx, key)
    const now = Date.now()
    if (current && current.scope !== scope) throw new IndexedNiftiUnavailable()
    if (current?.ready) {
      if (now - current.updated > TOUCH_MS) await result(filesIn(tx).put({ ...current, updated: now }))
      return current
    }
    if (current && now - current.updated < WRITER_LEASE_MS) return undefined
    if (current) await result(tx.objectStore('chunks').delete(chunkKeys(key)))
    const record: FileRecord = { key, generation, scope, parentKey, size: 0, updated: now, ready: false }
    await result(filesIn(tx).put(record))
    return record
  })
}

function changeWriter(key: string, generation: string, operation?: (tx: IDBTransaction, file: FileRecord) => Promise<void>) {
  return transaction(operation ? ['files', 'chunks'] : ['files'], 'readwrite', async tx => {
    const file = await readFile(tx, key)
    if (!file || file.ready || file.generation !== generation) throw CANCELLED()
    file.updated = Date.now()
    await operation?.(tx, file)
    await result(filesIn(tx).put(file))
    return file
  })
}

export async function prepareIndexedNifti(key: string, scope: string | undefined, open: () => Promise<IndexedStream>,
    signal?: AbortSignal, progress?: (value: { loaded: number; total?: number }) => void, options?: PrepareOptions): Promise<NiftiReader> {
  const generation = randomId()
  signal?.throwIfAborted()
  let current = await claim(key, scope, generation, options?.parentKey)
  while (!current) {
    await new Promise<void>(resolve => setTimeout(resolve, 180))
    signal?.throwIfAborted()
    current = await claim(key, scope, generation, options?.parentKey)
  }
  if (current.ready) return reader(current)

  let input: ReadableStreamDefaultReader<Uint8Array> | undefined
  const heartbeat = setInterval(() => { void changeWriter(key, generation).catch(() => undefined) }, WRITER_REFRESH_MS)
  try {
    signal?.throwIfAborted()
    const source = await open()
    input = source.stream.getReader()
    let chunk = new Uint8Array(CHUNK_BYTES), written = 0, index = 0, size = 0, lastProgress = 0
    const header = new Uint8Array(544)
    const flush = async () => {
      const bytes = new Blob([chunk.subarray(0, written)])
      await changeWriter(key, generation, async (tx, file) => {
        await result(tx.objectStore('chunks').put(bytes, [key, index]))
        file.size = size
      })
      written = 0; index++; chunk = new Uint8Array(CHUNK_BYTES)
    }
    for (;;) {
      signal?.throwIfAborted()
      const next = await input.read()
      if (next.done) break
      if (size < header.byteLength) header.set(next.value.subarray(0, header.byteLength - size), size)
      for (let offset = 0; offset < next.value.byteLength;) {
        const count = Math.min(CHUNK_BYTES - written, next.value.byteLength - offset)
        chunk.set(next.value.subarray(offset, offset + count), written)
        offset += count; written += count; size += count
        if (written === CHUNK_BYTES) await flush()
      }
      if (Date.now() - lastProgress > 150) { progress?.({ loaded: size, total: source.total }); lastProgress = Date.now() }
    }
    signal?.throwIfAborted()
    const validate = options?.validate ?? validateNifti
    validate(header.subarray(0, Math.min(size, header.byteLength)), size)
    if (written) await flush()
    const complete = await changeWriter(key, generation, async (_, file) => { file.ready = true })
    progress?.({ loaded: complete.size, total: complete.size })
    return reader(complete)
  } catch (cause) {
    await input?.cancel().catch(() => undefined)
    await transaction(['files', 'chunks'], 'readwrite', async tx => {
      const file = await readFile(tx, key)
      if (file?.generation === generation && !file.ready) await deleteFile(tx, key)
    }).catch(() => undefined)
    throw cause
  } finally { clearInterval(heartbeat) }
}

/** Extract a local archive member without creating a whole-member ArrayBuffer. */
export async function prepareTransientIndexedBlob(directory: string, scope: string | undefined,
    stream: ReadableStream<Uint8Array>, size: number, validate: () => void): Promise<Blob> {
  const key = `local-archive:${directory}:${randomId()}`
  const lease = new AbortController()
  const held = holdIndexedNifti(key, lease.signal).catch(() => undefined)
  try {
    await prepareIndexedNifti(key, scope, async () => ({ stream, total: size }), undefined, undefined, { validate })
    const chunks = await transaction(['chunks'], 'readonly', tx => result<Blob[]>(tx.objectStore('chunks').getAll(chunkKeys(key))))
    const blob = new Blob(chunks)
    if (blob.size !== size) throw new IndexedNiftiUnavailable()
    return blob
  } finally {
    // The returned Blob owns the backing references after the database rows are removed.
    lease.abort()
    await held
    await removeIndexedNifti(key).catch(() => undefined)
  }
}

/** Cancelled imports own only their unique archive directory, including unfinished chunks. */
export async function clearTransientIndexedBlobs(directory: string): Promise<void> {
  const prefix = `local-archive:${directory}:`
  await transaction(['files', 'chunks', 'holds'], 'readwrite', async tx => {
    const keys = await result<IDBValidKey[]>(filesIn(tx).getAllKeys(IDBKeyRange.bound(prefix, `${prefix}\uffff`)))
    for (const key of keys) if (typeof key === 'string') {
      await deleteFile(tx, key)
      await result(tx.objectStore('holds').delete(holdKeys(key)))
    }
  })
}

async function deleteFile(tx: IDBTransaction, key: string) {
  await Promise.all([result(filesIn(tx).delete(key)), result(tx.objectStore('chunks').delete(chunkKeys(key)))])
}

export function touchIndexedNifti(key: string) {
  return transaction(['files'], 'readwrite', async tx => {
    const record = await readFile(tx, key)
    if (record?.ready && Date.now() - record.updated > TOUCH_MS) await result(filesIn(tx).put({ ...record, updated: Date.now() }))
  })
}

/** Leases survive hand-over between viewport workers but expire after a tab crashes. */
export async function holdIndexedNifti(key: string, signal: AbortSignal): Promise<void> {
  if (signal.aborted) return
  const token = randomId()
  const renew = () => transaction(['holds'], 'readwrite', async tx => {
    if (!signal.aborted) await result(tx.objectStore('holds').put({ key, token, expires: Date.now() + LEASE_MS }))
  })
  await renew()
  const heartbeat = setInterval(() => { void renew().catch(() => undefined) }, REFRESH_MS)
  try {
    await new Promise<void>(resolve => {
      if (signal.aborted) resolve()
      else signal.addEventListener('abort', () => resolve(), { once: true })
    })
  } finally {
    clearInterval(heartbeat)
    await transaction(['holds'], 'readwrite', async tx => { await result(tx.objectStore('holds').delete([key, token])) })
  }
}

async function hasLiveHold(tx: IDBTransaction, file: FileRecord) {
  const holds = tx.objectStore('holds')
  const active = await result<Hold[]>(holds.getAll(holdKeys(file.parentKey ?? file.key)))
  return active.some(hold => hold.expires > Date.now())
}

function removeIfIdle(key: string, snapshot?: FileRecord) {
  return transaction(['files', 'chunks', 'holds'], 'readwrite', async tx => {
    const current = await readFile(tx, key)
    if (!current || (snapshot && (snapshot.updated < current.updated || snapshot.generation !== current.generation))) return []
    if (await hasLiveHold(tx, current)) return []
    const children = await result<FileRecord[]>(filesIn(tx).index('parentKey').getAll(key))
    const group = [current, ...children]
    if (group.some(file => !file.ready && Date.now() - file.updated < WRITER_LEASE_MS)) return []
    for (const file of group) await deleteFile(tx, file.key)
    return group
  })
}

export async function removeIndexedNifti(key: string): Promise<void> { await removeIfIdle(key) }

export async function cleanupIndexedNifti({ idleMs, maxBytes, maxFiles, endedScope }: CleanupOptions): Promise<void> {
  if (endedScope) {
    await transaction(['endedScopes', 'files', 'chunks', 'holds'], 'readwrite', async tx => {
      await result(tx.objectStore('endedScopes').put({ scope: endedScope, expires: Date.now() + ENDED_SCOPE_MS }))
      const owned = await result<FileRecord[]>(filesIn(tx).index('scope').getAll(endedScope))
      for (const file of owned) {
        await deleteFile(tx, file.key)
        await result(tx.objectStore('holds').delete(holdKeys(file.key)))
      }
    })
    return
  }
  const files = await transaction(['files', 'holds', 'endedScopes'], 'readwrite', async tx => {
    const holds = tx.objectStore('holds'), endedScopes = tx.objectStore('endedScopes'), now = Date.now()
    for (const hold of await result<Hold[]>(holds.getAll())) if (hold.expires <= now) await result(holds.delete([hold.key, hold.token]))
    for (const scope of await result<{ scope: string; expires: number }[]>(endedScopes.getAll())) {
      if (scope.expires <= now) await result(endedScopes.delete(scope.scope))
    }
    return result<FileRecord[]>(filesIn(tx).getAll())
  })
  let bytes = files.reduce((sum, file) => sum + file.size, 0), count = files.length
  const removed = new Set<string>()
  for (const file of files.sort((a, b) => a.updated - b.updated)) {
    if (removed.has(file.key)) continue
    const elapsed = Date.now() - file.updated
    if (elapsed < (file.ready ? idleMs : WRITER_LEASE_MS) && bytes <= maxBytes && count <= maxFiles) continue
    for (const cleared of await removeIfIdle(file.key, file)) { removed.add(cleared.key); bytes -= cleared.size; count-- }
  }
}
