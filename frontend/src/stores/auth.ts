import { computed, ref } from 'vue'
import { defineStore } from 'pinia'
import { ApiError, request, setCsrfToken } from '../api/client'
import type { Identity, PlatformConfig, User } from '../types'
import { SHOW_DEMO_HINTS } from '../config/display'
import { useImagingImportsStore } from './imagingImports'
import { useReadingSessionStore } from './readingSession'
import { setReadingCacheScope } from '../utils/reading/loadVolume'
import { resetPsmaRegionCache } from '../utils/reading/psmaRegion'
import { randomId } from '../utils/randomId'

export const useAuthStore = defineStore('auth', () => {
  const user = ref<User | null>(null)
  const config = ref<PlatformConfig | null>(null)
  const configError = ref('')
  const restored = ref(false)
  const idleMinutes = ref(30)
  const sessionExpiresAt = ref('')
  const isAdmin = computed(() => user.value?.roles.includes('admin') ?? false)
  const roleLabel = computed(() => isAdmin.value ? '管理员' : '医生')
  const showDemoHints = computed(() => SHOW_DEMO_HINTS && config.value?.demo === true)
  let lifecycle = 0
  let loginPending = false
  let readingScope = ''

  function accept(identity: Identity) {
    lifecycle++
    resetPsmaRegionCache()
    readingScope = `${identity.user.id}:${identity.expires_at}`
    setReadingCacheScope(readingScope)
    user.value = identity.user
    idleMinutes.value = identity.idle_minutes
    sessionExpiresAt.value = identity.expires_at
    setCsrfToken(identity.csrf_token)
    restored.value = true
  }
  function clear() {
    lifecycle++
    useImagingImportsStore().reset()
    const cleanup = useReadingSessionStore().reset(readingScope).catch(() => undefined)
    resetPsmaRegionCache()
    readingScope = ''
    setReadingCacheScope('')
    user.value = null
    sessionExpiresAt.value = ''
    setCsrfToken('')
    restored.value = true
    return cleanup
  }
  async function loadConfig() {
    configError.value = ''
    try { config.value = await request<PlatformConfig>('/config') }
    catch (error) { configError.value = (error as Error).message }
  }
  async function restore() {
    if (restored.value) return
    const started = lifecycle
    try { const identity = await request<Identity>('/auth/me'); if (started === lifecycle) accept(identity) }
    catch (error) {
      if (started !== lifecycle) return
      if (error instanceof ApiError && error.status === 401) clear()
      else throw error
    }
  }
  async function login(username: string, password: string) {
    if (loginPending) throw new ApiError(409, '正在登录，请稍候')
    loginPending = true
    const started = ++lifecycle
    try {
      const identity = await request<Identity>('/auth/login', { method: 'POST', body: JSON.stringify({ username, password }) })
      if (started !== lifecycle) throw new ApiError(409, '登录状态已变化，请重新登录')
      accept(identity)
      broadcast('login')
    } finally { loginPending = false }
  }
  async function logout() {
    try { await request<void>('/auth/logout', { method: 'POST' }) }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 401) throw error }
    clear()
    broadcast('logout')
  }
  async function changePassword(oldPassword: string, newPassword: string) {
    await request<void>('/auth/password', { method: 'POST', body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }) })
    clear()
    broadcast('logout')
  }
  function broadcast(action: 'login' | 'logout') {
    // 仅广播状态变化，不向 localStorage 保存会话凭证。
    try { localStorage.setItem('pds:auth-change', JSON.stringify({ action, nonce: randomId() })) } catch { /* 隐私模式仍由服务端校验 */ }
  }
  return { user, config, configError, restored, idleMinutes, sessionExpiresAt, isAdmin, roleLabel, showDemoHints, loadConfig, restore, login, logout, clear, changePassword }
})
