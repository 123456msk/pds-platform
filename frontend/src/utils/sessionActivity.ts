const STORAGE_KEY = 'pds:session-activity:v1'
type SharedActivity = { session: string; activity: number; heartbeat: number }

/** Only timestamps and a non-secret identity (user id + absolute expiry) cross tabs. */
export function createSessionActivity(session: string, idleMs: number, heartbeat: () => Promise<unknown>) {
  let lastActivity = Date.now(), lastInput = 0, lastSentInput = 0, lastBeat = 0, lastPublished = 0, stopped = false, sending = false
  let channel: BroadcastChannel | undefined
  const beatInterval = Math.max(50, Math.min(30000, idleMs / 3))
  const publishInterval = Math.max(20, Math.min(1000, idleMs / 10))
  function merge(value: unknown) {
    if (!value || typeof value !== 'object') return
    const data = value as SharedActivity, now = Date.now()
    if (data.session !== session || !Number.isFinite(data.activity) || !Number.isFinite(data.heartbeat) || data.activity > now + 2000 || data.heartbeat > now + 2000) return
    lastActivity = Math.max(lastActivity, data.activity); lastBeat = Math.max(lastBeat, data.heartbeat)
    if (lastInput <= lastBeat) lastSentInput = lastInput
  }
  function readStored() {
    try { const text = localStorage.getItem(STORAGE_KEY); if (text) merge(JSON.parse(text)) } catch { /* BroadcastChannel still works when storage is restricted. */ }
  }
  // A reload must not reset a session's shared idle clock or generate a heartbeat.
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null') as SharedActivity | null
    if (saved?.session === session && Number.isFinite(saved.activity) && saved.activity <= Date.now() + 2000) lastActivity = saved.activity
  } catch { /* A new session begins without stored activity. */ }
  readStored()
  function publish() {
    if (stopped) return
    readStored()
    const data: SharedActivity = { session, activity: lastActivity, heartbeat: lastBeat }
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(data)) } catch { /* No credentials or file contents are persisted. */ }
    channel?.postMessage(data); lastPublished = Date.now()
  }
  function storage(event: StorageEvent) {
    if (event.key !== STORAGE_KEY || !event.newValue) return
    try { merge(JSON.parse(event.newValue)) } catch { /* Ignore incomplete messages. */ }
  }
  try { channel = new BroadcastChannel('pds-session-activity'); channel.onmessage = event => merge(event.data) } catch { /* Storage events are sufficient on older browsers. */ }
  window.addEventListener('storage', storage)
  async function maybeHeartbeat() {
    if (stopped || sending || document.visibilityState !== 'visible') return
    readStored()
    if (lastInput <= lastSentInput || Date.now() - lastBeat < beatInterval) return
    sending = true
    const send = async () => {
      readStored()
      if (stopped || document.visibilityState !== 'visible' || lastInput <= lastSentInput || Date.now() - lastBeat < beatInterval) return
      lastBeat = Date.now(); lastSentInput = lastInput; publish()
      try { await heartbeat() } catch { /* The API layer handles 401; new real input can retry network errors. */ }
    }
    try {
      if (navigator.locks) await navigator.locks.request(`pds-session-heartbeat:${session}`, { ifAvailable: true }, lock => lock ? send() : undefined)
      else await send()
    } finally { sending = false }
  }
  return {
    pollInterval: Math.max(50, Math.min(15000, idleMs / 6)),
    sync() { readStored(); return lastActivity },
    record() {
      if (stopped || document.visibilityState !== 'visible') return
      lastActivity = lastInput = Date.now()
      if (Date.now() - lastPublished >= publishInterval) publish()
      void maybeHeartbeat()
    },
    flush() { if (lastInput) publish() },
    maybeHeartbeat,
    stop() { stopped = true; channel?.close(); window.removeEventListener('storage', storage) },
  }
}
