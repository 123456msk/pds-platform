import { randomId } from './randomId'

const DATABASE = 'pds-record-edit-locks-v1'
const STORE = 'locks'
const LEASE_MS = 2 * 60 * 1000
const RENEW_MS = 20 * 1000
const RETRY_MS = 800

type Lease = { name: string; owner: string; expiresAt: number }
export interface IndexedRecordLock {
  readonly signal: AbortSignal
  assertOwned(): Promise<void>
}
type LockOptions = { ifAvailable?: boolean; signal?: AbortSignal }
let database: Promise<IDBDatabase> | undefined
let releaseChannel: BroadcastChannel | null | undefined

export function supportsIndexedRecordLocks() {
  try { return typeof globalThis.indexedDB?.open === 'function' }
  catch { return false }
}

function openDatabase() {
  return database ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DATABASE, 1)
    request.onupgradeneeded = () => { request.result.createObjectStore(STORE, { keyPath: 'name' }) }
    request.onerror = () => reject(request.error)
    let blocked = false
    request.onblocked = () => { blocked = true; reject(new Error('浏览器编辑锁暂不可用')) }
    request.onsuccess = () => {
      const connection = request.result
      if (blocked) { connection.close(); return }
      connection.onclose = () => { database = undefined }
      connection.onversionchange = () => { connection.close(); database = undefined }
      resolve(connection)
    }
  }).catch(error => { database = undefined; throw error })
}

function readLease(request: IDBRequest<unknown>): Promise<Lease | undefined> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result as Lease | undefined)
    request.onerror = () => reject(request.error)
  })
}

async function updateLease<T>(name: string, change: (store: IDBObjectStore, current: Lease | undefined) => T): Promise<T> {
  const connection = await openDatabase()
  const tx = connection.transaction(STORE, 'readwrite')
  const store = tx.objectStore(STORE)
  const finished = new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve()
    tx.onabort = () => reject(tx.error ?? new Error('浏览器编辑锁事务已取消'))
  })
  const changed = readLease(store.get(name)).then(current => change(store, current))
  try {
    const [value] = await Promise.all([changed, finished])
    return value
  } catch (error) {
    try { tx.abort() } catch { /* The transaction already ended. */ }
    throw error
  }
}

function channel() {
  if (releaseChannel === undefined) {
    try { releaseChannel = new BroadcastChannel(DATABASE) }
    catch { releaseChannel = null }
  }
  return releaseChannel
}

function waitForRelease(name: string, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const notifications = channel()
    const finish = () => { cleanup(); resolve() }
    const timeout = window.setTimeout(finish, RETRY_MS)
    const message = (event: MessageEvent) => { if (event.data === name) finish() }
    const cancel = () => { cleanup(); reject(signal?.reason) }
    const cleanup = () => {
      window.clearTimeout(timeout)
      notifications?.removeEventListener('message', message)
      signal?.removeEventListener('abort', cancel)
    }
    notifications?.addEventListener('message', message)
    signal?.addEventListener('abort', cancel, { once: true })
    if (signal?.aborted) cancel()
  })
}

function lockLost() {
  return new DOMException('编辑保护已失效，请重新取得编辑权限后再操作', 'InvalidStateError')
}

/** The read and update run in one read-write transaction, so two tabs cannot claim a live lease. */
export async function requestIndexedRecordLock<T>(name: string, options: LockOptions,
    callback: (lock: IndexedRecordLock | null) => T | Promise<T>): Promise<T> {
  const { signal } = options
  signal?.throwIfAborted()
  const owner = randomId()
  const claim = () => updateLease(name, (store, current) => {
    const now = Date.now()
    if (current && current.expiresAt > now) return false
    store.put({ name, owner, expiresAt: now + LEASE_MS } satisfies Lease)
    return true
  })
  while (!await claim()) {
    signal?.throwIfAborted()
    if (options.ifAvailable) return callback(null)
    await waitForRelease(name, signal)
  }

  const lost = new AbortController()
  const lock: IndexedRecordLock = {
    signal: lost.signal,
    async assertOwned() {
      lost.signal.throwIfAborted()
      try {
        const renewed = await updateLease(name, (store, current) => {
          const now = Date.now()
          if (current?.owner !== owner || current.expiresAt <= now) return false
          store.put({ ...current, expiresAt: now + LEASE_MS })
          return true
        })
        if (!renewed) throw lockLost()
      } catch {
        lost.abort(lockLost())
        throw lost.signal.reason
      }
      lost.signal.throwIfAborted()
    },
  }
  const renew = () => { void lock.assertOwned().catch(() => undefined) }
  const suspend = () => lost.abort(new DOMException('页面已离开', 'AbortError'))
  const visibility = () => { if (document.visibilityState === 'visible') renew() }
  const timer = window.setInterval(renew, RENEW_MS)
  window.addEventListener('pagehide', suspend, { once: true })
  window.addEventListener('focus', renew)
  document.addEventListener('visibilitychange', visibility)
  let stopWaiting: (() => void) | undefined
  try {
    signal?.throwIfAborted()
    const invalidated = new Promise<never>((_, reject) => {
      stopWaiting = () => reject(lost.signal.reason)
      lost.signal.addEventListener('abort', stopWaiting, { once: true })
    })
    return await Promise.race([Promise.resolve().then(() => callback(lock)), invalidated])
  } finally {
    if (stopWaiting) lost.signal.removeEventListener('abort', stopWaiting)
    window.clearInterval(timer)
    window.removeEventListener('pagehide', suspend)
    window.removeEventListener('focus', renew)
    document.removeEventListener('visibilitychange', visibility)
    // Deleting checks the owner too, in case a delayed callback ends after the lease expired.
    const released = await updateLease(name, (store, current) => {
      if (current?.owner !== owner) return false
      store.delete(name)
      return true
    }).catch(() => false)
    if (released) channel()?.postMessage(name)
  }
}
