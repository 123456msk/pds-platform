import { computed, readonly, ref, shallowRef } from 'vue'
import { detailTabName, type DetailResource } from './detailTabs'

export type RecordEditingStatus = 'idle' | 'acquiring' | 'editing' | 'readonly' | 'unsupported'
const resource = shallowRef<DetailResource | null>(null)
const status = ref<RecordEditingStatus>('idle')
export const recordEditingState = {
  resource: readonly(resource),
  status: readonly(status),
  readonly: computed(() => resource.value !== null && status.value !== 'editing'),
}

export class RecordEditingError extends Error {}
type Entry = {
  resource: DetailResource
  controller: AbortController
  owned: boolean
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
      if (data?.type === 'focus-record' && typeof data.key === 'string' && entries.get(data.key)?.owned) window.focus()
    }
  }
} catch { /* Locking remains available when cross-page messaging is restricted. */ }
const lockName = (key: string) => `pds-record-edit:${key}`
const supportsLocks = () => typeof navigator !== 'undefined' && !!navigator.locks?.request
const denied = () => new RecordEditingError('此记录已在其他标签页编辑，请返回已打开的页面操作')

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
async function hold(entry: Entry) {
  if (entry.closed) return
  entry.owned = true
  if (active === entry) { status.value = 'editing'; window.name = detailTabName(entry.resource) }
  await new Promise<void>(resolve => { entry.release = resolve; closeWhenIdle(entry) })
  entry.owned = false
}
async function acquire(entry: Entry) {
  if (entry.acquiring || entry.closed) return
  entry.acquiring = true
  try {
    const granted = await navigator.locks.request(lockName(entry.resource.key), { mode: 'exclusive', ifAvailable: true }, async lock => {
      if (!lock) return false
      await hold(entry)
      return true
    })
    if (granted || entry.closed || !entry.route) return
    if (active === entry) { status.value = 'readonly'; forgetName(entry) }
    // Queue natively: closing/navigating away from the owner automatically hands over.
    await navigator.locks.request(lockName(entry.resource.key), { mode: 'exclusive', signal: entry.controller.signal }, () => hold(entry))
  } catch (error) {
    if (!entry.closed && active === entry && !(error instanceof DOMException && error.name === 'AbortError')) status.value = 'unsupported'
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
    entry = { resource: next, controller: new AbortController(), owned: false, route: true, requests: 0, closed: false }
    entries.set(next.key, entry)
    active = entry
    status.value = 'acquiring'
    void acquire(entry)
  } else {
    entry.route = true; entry.resource = next; active = entry
    status.value = entry.owned ? 'editing' : 'acquiring'
    if (entry.owned) window.name = detailTabName(next)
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

/** Also covers parent-page deletion and uploads that finish packing after route changes. */
export async function withMutationPermission<T>(path: string, method: string, action: () => Promise<T>): Promise<T> {
  if (['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())) return action()
  const target = mutationResource(path)
  if (!target) return action()
  if (!supportsLocks()) throw new RecordEditingError('当前浏览器不支持多页编辑保护，请使用新版 Chrome 或 Edge 打开本机地址或 HTTPS 网站')
  const entry = entries.get(target.key)
  if (entry && !entry.closed) {
    if (entry.ready) await entry.ready
    if (!entry.owned) throw denied()
    entry.requests++
    try { return await action() }
    finally { entry.requests--; closeWhenIdle(entry) }
  }
  // Keep background uploads serialized against other tabs while sharing the
  // lock with concurrent requests belonging to this tab.
  const transient: Entry = { resource: target, controller: new AbortController(), owned: false, route: false, requests: 1, closed: false }
  let accept!: () => void, reject!: (error: unknown) => void
  transient.ready = new Promise<void>((resolve, fail) => { accept = resolve; reject = fail })
  entries.set(target.key, transient)
  void navigator.locks.request(lockName(target.key), { mode: 'exclusive', ifAvailable: true }, lock => {
    if (!lock) {
      reject(denied()); transient.ready = undefined
      if (transient.route) void acquire(transient)
      return
    }
    const holding = hold(transient)
    accept(); transient.ready = undefined
    return holding
  }).catch(error => reject(error instanceof RecordEditingError ? error : new RecordEditingError('无法建立多页编辑保护，请刷新页面后重试')))
  try { await transient.ready; return await action() }
  finally { transient.requests--; closeWhenIdle(transient) }
}

export function clearRecordEditingSession() { jobs.clear(); activateRecordEditing(null) }

/** A patient deletion also needs every child examination's editing permission. */
export function withPatientDeletionPermission<T>(examinationIds: number[], action: () => Promise<T>): Promise<T> {
  const ids = [...new Set(examinationIds)].sort((a, b) => a - b)
  const next = (index: number): Promise<T> => index === ids.length ? action() :
    withMutationPermission(`/examinations/${ids[index]}`, 'DELETE', () => next(index + 1))
  return next(0)
}

/** Notify the existing owner; never create a third tab from a read-only copy. */
export function focusRecordEditingOwner(): boolean {
  if (!resource.value || !pageChannel) return false
  pageChannel.postMessage({ type: 'focus-record', key: resource.value.key })
  return true
}
