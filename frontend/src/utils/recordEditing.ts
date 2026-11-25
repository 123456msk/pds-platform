import { computed, readonly, ref, shallowRef } from 'vue'
import { detailTabName, type DetailResource } from './detailTabs'
import { requestIndexedRecordLock, supportsIndexedRecordLocks, type IndexedRecordLock } from './indexedRecordLocks'

export type RecordEditingStatus = 'idle' | 'acquiring' | 'editing' | 'readonly' | 'lost' | 'unsupported'
const resource = shallowRef<DetailResource | null>(null)
const status = ref<RecordEditingStatus>('idle')
export const recordEditingState = {
  resource: readonly(resource),
  status: readonly(status),
  readonly: computed(() => resource.value !== null && status.value !== 'editing'),
}

export class RecordEditingError extends Error {}
type EditingLock = Partial<IndexedRecordLock>
type Entry = {
  resource: DetailResource
  controller: AbortController
  lock?: EditingLock
  route: boolean
  requests: number
  closed: boolean
  ready?: Promise<void>
  acquiring?: boolean
  release?: () => void
}
const entries = new Map<string, Entry>()
const jobs = new Map<number, number>()
let active: Entry | undefined
let pageChannel: BroadcastChannel | undefined
try {
  if (typeof BroadcastChannel !== 'undefined') {
    pageChannel = new BroadcastChannel('pds-record-pages')
    pageChannel.onmessage = ({ data }) => {
      if (data?.type === 'focus-record' && typeof data.key === 'string' && entries.get(data.key)?.lock) window.focus()
    }
  }
} catch { /* Locking remains available when cross-page messaging is restricted. */ }
const lockName = (key: string) => `pds-record-edit:${key}`
const supportsLocks = () => Boolean(navigator.locks?.request) || supportsIndexedRecordLocks()
const denied = () => new RecordEditingError('此记录已在其他标签页编辑，请返回已打开的页面操作')
const lockLost = () => new RecordEditingError('编辑保护已中断，请刷新页面后再操作')
const locksUnavailable = () => new RecordEditingError('无法建立多页编辑保护，请检查浏览器是否允许此网站保存本地数据')

async function requestEditingLock<T>(key: string, options: { ifAvailable?: boolean; signal?: AbortSignal },
  callback: (lock: EditingLock | null) => T | Promise<T>): Promise<T> {
  const name = lockName(key)
  if (navigator.locks?.request) {
    const nativeOptions = options.ifAvailable ? { ifAvailable: true } : { signal: options.signal }
    return navigator.locks.request(name, { mode: 'exclusive', ...nativeOptions }, lock => callback(lock ? {} : null))
  }
  return requestIndexedRecordLock(name, options, callback)
}

function forgetName(entry: Entry) {
  if (window.name === detailTabName(entry.resource)) window.name = ''
}
function closeWhenIdle(entry: Entry) {
  if (entry.route || entry.requests || entry.closed) return
  entry.closed = true
  entry.controller.abort()
  entry.release?.()
  forgetName(entry)
  if (entries.get(entry.resource.key) === entry) entries.delete(entry.resource.key)
}
async function hold(entry: Entry, lock: EditingLock) {
  if (entry.closed || lock.signal?.aborted) return
  entry.lock = lock
  if (active === entry) { status.value = 'editing'; window.name = detailTabName(entry.resource) }
  const onLoss = () => {
    entry.lock = undefined
    if (active === entry && !entry.closed) { status.value = 'lost'; forgetName(entry) }
    entry.release?.()
  }
  try {
    await new Promise<void>(resolve => {
      entry.release = resolve
      lock.signal?.addEventListener('abort', onLoss, { once: true })
      closeWhenIdle(entry)
    })
  } finally {
    lock.signal?.removeEventListener('abort', onLoss)
    entry.lock = undefined
    entry.release = undefined
  }
}
async function acquire(entry: Entry) {
  if (entry.acquiring || entry.closed) return
  entry.acquiring = true
  try {
    const granted = await requestEditingLock(entry.resource.key, { ifAvailable: true, signal: entry.controller.signal }, async lock => {
      if (!lock) return false
      await hold(entry, lock)
      return true
    })
    if (granted || entry.closed || !entry.route) return
    if (active === entry) { status.value = 'readonly'; forgetName(entry) }
    // Closing or navigating away from the owner automatically hands over.
    await requestEditingLock(entry.resource.key, { signal: entry.controller.signal }, lock => { if (lock) return hold(entry, lock) })
  } catch (error) {
    if (!entry.closed && active === entry && status.value !== 'lost' && !(error instanceof DOMException && error.name === 'AbortError')) status.value = 'unsupported'
  } finally {
    entry.acquiring = false
    if (entry.closed && entries.get(entry.resource.key) === entry) entries.delete(entry.resource.key)
  }
}

/** AppLayout owns the route reference; requests keep a departing tab's lock alive. */
export function activateRecordEditing(next: DetailResource | null) {
  if (active && active.resource.key === next?.key && !active.closed) {
    active.resource = next!
    resource.value = next
    return
  }
  const previous = active
  active = undefined
  if (previous) { previous.route = false; closeWhenIdle(previous) }
  resource.value = next
  if (!next) { status.value = 'idle'; return }
  if (!supportsLocks()) { status.value = 'unsupported'; return }
  let entry = entries.get(next.key)
  if (!entry || entry.closed) {
    entry = { resource: next, controller: new AbortController(), route: true, requests: 0, closed: false }
    entries.set(next.key, entry)
    active = entry
    status.value = 'acquiring'
    void acquire(entry)
  } else {
    entry.route = true; entry.resource = next; active = entry
    status.value = entry.lock ? 'editing' : 'acquiring'
    if (entry.lock) window.name = detailTabName(next)
    else if (!entry.ready) void acquire(entry)
  }
}

function mutationResource(path: string): DetailResource | null {
  const pathname = new URL(path, window.location.origin).pathname.replace(/^\/api(?=\/)/, '')
  let match = pathname.match(/^\/patients\/(\d+)\/examinations\/(\d+)(?:\/|$)/)
  if (match) return { kind: 'examination', id: Number(match[2]), patientId: Number(match[1]), key: `examination:${Number(match[2])}`, path: `/patients/${match[1]}/examinations/${match[2]}` }
  match = pathname.match(/^\/examinations\/(\d+)(?:\/|$)/)
  if (match) return { kind: 'examination', id: Number(match[1]), key: `examination:${Number(match[1])}`, path: '' }
  match = pathname.match(/^\/patients\/(\d+)(?:\/|$)/)
  if (match) return { kind: 'patient', id: Number(match[1]), key: `patient:${Number(match[1])}`, path: `/patients/${match[1]}` }
  match = pathname.match(/^\/analysis-jobs\/(\d+)(?:\/|$)/)
  if (match) {
    const examinationId = jobs.get(Number(match[1]))
    if (!examinationId) throw new RecordEditingError('请刷新检查页面后再操作此分析任务')
    return { kind: 'examination', id: examinationId, key: `examination:${examinationId}`, path: '' }
  }
  return null
}

/** Bind job-only mutation URLs to the examination from their authorized GET response. */
export function registerRecordResponse(path: string, data: unknown) {
  const match = path.match(/^\/examinations\/(\d+)\/(?:workflow|reading)(?:\?|$)/)
  if (!match || !data || typeof data !== 'object') return
  const examinationId = Number(match[1]), value = data as { jobs?: { id: number }[]; stages?: Record<string, { id: number }>; sources?: { job_id?: number }[] }
  for (const job of [...(value.jobs ?? []), ...Object.values(value.stages ?? {})]) if (Number.isSafeInteger(job?.id)) jobs.set(job.id, examinationId)
  for (const source of value.sources ?? []) if (Number.isSafeInteger(source.job_id)) jobs.set(source.job_id!, examinationId)
}

async function runMutation<T>(entry: Entry, action: (signal?: AbortSignal) => Promise<T>): Promise<T> {
  const lock = entry.lock
  if (!lock) throw active === entry && status.value === 'lost' ? lockLost() : denied()
  entry.requests++
  try {
    if (lock.assertOwned) {
      try { await lock.assertOwned() } catch { throw lockLost() }
    }
    if (entry.lock !== lock || lock.signal?.aborted) throw lockLost()
    return await action(lock.signal)
  } finally { entry.requests--; closeWhenIdle(entry) }
}

/** Also covers parent-page deletion and uploads that finish packing after route changes. */
export async function withMutationPermission<T>(path: string, method: string, action: (signal?: AbortSignal) => Promise<T>): Promise<T> {
  if (['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())) return action()
  const target = mutationResource(path)
  if (!target) return action()
  if (!supportsLocks()) throw locksUnavailable()
  const entry = entries.get(target.key)
  if (entry && !entry.closed) {
    if (entry.ready) await entry.ready
    return runMutation(entry, action)
  }
  // Keep background uploads serialized against other tabs while sharing the
  // lock with concurrent requests belonging to this tab.
  const transient: Entry = { resource: target, controller: new AbortController(), route: false, requests: 1, closed: false }
  let accept!: () => void, reject!: (error: unknown) => void
  transient.ready = new Promise<void>((resolve, fail) => { accept = resolve; reject = fail })
  entries.set(target.key, transient)
  void requestEditingLock(target.key, { ifAvailable: true }, lock => {
    if (!lock) {
      reject(denied()); transient.ready = undefined
      if (transient.route) void acquire(transient)
      return
    }
    const holding = hold(transient, lock)
    accept(); transient.ready = undefined
    return holding
  }).catch(error => reject(error instanceof RecordEditingError ? error : locksUnavailable()))
  try { await transient.ready; return await runMutation(transient, action) }
  finally { transient.requests--; closeWhenIdle(transient) }
}

export function clearRecordEditingSession() { jobs.clear(); activateRecordEditing(null) }

/** A patient deletion also needs every child examination's editing permission. */
export function withPatientDeletionPermission<T>(examinationIds: number[], action: (signal?: AbortSignal) => Promise<T>): Promise<T> {
  const ids = [...new Set(examinationIds)].sort((a, b) => a - b)
  const next = (index: number, signals: AbortSignal[]): Promise<T> => index === ids.length
    ? action(signals.length ? AbortSignal.any(signals) : undefined)
    : withMutationPermission(`/examinations/${ids[index]}`, 'DELETE', signal => next(index + 1, signal ? [...signals, signal] : signals))
  return next(0, [])
}

/** Notify the existing owner; never create a third tab from a read-only copy. */
export function focusRecordEditingOwner(): boolean {
  if (!resource.value || !pageChannel) return false
  pageChannel.postMessage({ type: 'focus-record', key: resource.value.key })
  return true
}
