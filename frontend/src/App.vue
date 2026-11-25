<script setup lang="ts">
import { onMounted, onUnmounted, watch } from 'vue'
import { ElConfigProvider } from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import { useRouter } from 'vue-router'
import { useAuthStore } from './stores/auth'
import { useReadingSessionStore } from './stores/readingSession'
import { request } from './api/client'
import { createSessionActivity } from './utils/sessionActivity'
import { maintainReadingCache, setReadingCacheExamination } from './utils/reading/loadVolume'

const auth = useAuthStore()
const readingSession = useReadingSessionStore()
const router = useRouter()
let activitySession: ReturnType<typeof createSessionActivity> | undefined
let timer = 0
let lastIdentityCheck = 0
watch(() => {
  const route = router.currentRoute.value
  return route.params.examinationId ?? route.query.examinationId
}, examination => {
  setReadingCacheExamination(typeof examination === 'string' ? examination : undefined)
}, { immediate: true })

function expire(event?: Event) {
  if (!auth.user) return
  auth.clear()
  const reason = event instanceof CustomEvent ? event.detail : 'expired'
  void router.replace({ name: 'login', query: { reason } })
}
function syncTabs(event: StorageEvent) {
  if (event.key === 'pds:auth-change' && event.newValue) void auth.clear().finally(() => window.location.reload())
}
watch(() => [auth.user?.id, auth.sessionExpiresAt, auth.idleMinutes], () => {
  activitySession?.stop(); activitySession = undefined; window.clearInterval(timer); lastIdentityCheck = 0
  if (!auth.user || !auth.sessionExpiresAt) return
  activitySession = createSessionActivity(`${auth.user.id}:${auth.sessionExpiresAt}`, auth.idleMinutes * 60000, () => request('/auth/activity', { method: 'POST' }))
  timer = window.setInterval(check, activitySession.pollInterval)
}, { immediate: true })
function activity(event: Event) { if (event.isTrusted) activitySession?.record() }
function dragging(event: PointerEvent) { if (event.buttons) activity(event) }
function visibility() { if (document.visibilityState === 'visible') void check(); else activitySession?.flush() }
function warnLocalEdits(event: BeforeUnloadEvent) {
  if (auth.user && readingSession.hasUnsavedChanges()) { event.preventDefault(); event.returnValue = '' }
}
async function check() {
  if (document.visibilityState === 'visible') maintainReadingCache()
  if (!auth.user || !activitySession) return
  if (Date.now() - activitySession.sync() > auth.idleMinutes * 60000) { expire(); return }
  void activitySession.maybeHeartbeat()
  if (Date.now() - lastIdentityCheck < 15000) return
  lastIdentityCheck = Date.now()
  // The server's /me endpoint checks session expiry without extending idle time.
  try {
    await request('/auth/me')
  } catch { /* The request layer handles 401; temporary network errors preserve the UI. */ }
}
onMounted(() => {
  void auth.loadConfig()
  maintainReadingCache()
  window.addEventListener('pds:session-expired', expire)
  window.addEventListener('storage', syncTabs)
  window.addEventListener('pointerdown', activity, { passive: true })
  window.addEventListener('pointermove', dragging, { passive: true })
  window.addEventListener('pointerup', activity, { passive: true })
  window.addEventListener('wheel', activity, { passive: true })
  window.addEventListener('keydown', activity)
  window.addEventListener('beforeunload', warnLocalEdits)
  window.addEventListener('focus', check)
  document.addEventListener('visibilitychange', visibility)
})
onUnmounted(() => {
  window.removeEventListener('pds:session-expired', expire)
  window.removeEventListener('storage', syncTabs)
  window.removeEventListener('pointerdown', activity)
  window.removeEventListener('pointermove', dragging)
  window.removeEventListener('pointerup', activity)
  window.removeEventListener('wheel', activity)
  window.removeEventListener('keydown', activity)
  window.removeEventListener('beforeunload', warnLocalEdits)
  window.removeEventListener('focus', check)
  document.removeEventListener('visibilitychange', visibility)
  activitySession?.stop()
  window.clearInterval(timer)
})
</script>

<template><ElConfigProvider :locale="zhCn"><RouterView /></ElConfigProvider></template>
