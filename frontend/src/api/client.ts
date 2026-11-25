import { clearRecordEditingSession, RecordEditingError, registerRecordResponse, withMutationPermission } from '../utils/recordEditing'

export class ApiError extends Error {
  constructor(public status: number, message: string, public retryAfter = 0, public code = '') { super(message) }
}

let csrfToken = ''
let sessionGeneration = 0
export const apiSessionGeneration = () => sessionGeneration
export function setCsrfToken(token: string) { csrfToken = token; sessionGeneration++; if (!token) clearRecordEditingSession() }

export async function request<T>(path: string, options: RequestInit = {}, timeoutMs = 15000): Promise<T> {
  try { return await withMutationPermission(path, options.method || 'GET', lock => performRequest<T>(path, options, timeoutMs, lock)) }
  catch (error) {
    if (error instanceof RecordEditingError) throw new ApiError(409, error.message)
    throw error
  }
}

async function performRequest<T>(path: string, options: RequestInit, timeoutMs: number, lock?: AbortSignal): Promise<T> {
  const controller = new AbortController()
  const relatedSignals = [options.signal, lock].filter((signal): signal is AbortSignal => signal != null)
  const signal = relatedSignals.length ? AbortSignal.any([controller.signal, ...relatedSignals]) : controller.signal
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  const requestToken = csrfToken
  const requestGeneration = sessionGeneration
  try {
    const isForm = typeof FormData !== 'undefined' && options.body instanceof FormData
    const response = await fetch(`/api${path}`, {
      ...options,
      credentials: 'same-origin',
      signal,
      headers: isForm
        ? { ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}), ...options.headers }
        : { 'Content-Type': 'application/json', ...(csrfToken ? { 'X-CSRF-Token': csrfToken } : {}), ...options.headers },
    })
    if (!response.ok) {
      const data = await response.json().catch(() => ({}))
      if (response.status === 401 && path !== '/auth/login' && requestToken === csrfToken && requestGeneration === sessionGeneration) window.dispatchEvent(new CustomEvent('pds:session-expired', { detail: response.headers.get('X-Session-Reason') || 'expired' }))
      const retry = Number(response.headers.get('Retry-After') || 0)
      throw new ApiError(response.status, typeof data.detail === 'string' ? data.detail : '请求失败，请稍后重试', Number.isFinite(retry) ? Math.max(0, retry) : 0, response.headers.get('X-Auth-Error') || '')
    }
    const data = response.status === 204 ? undefined as T : await response.json() as T
    registerRecordResponse(path, data)
    return data
  } catch (error) {
    if (error instanceof ApiError) throw error
    if (lock?.aborted || options.signal?.aborted) throw new ApiError(409, '编辑保护已中断，请刷新页面后再操作')
    throw new ApiError(0, '无法连接服务，请检查院内网络后重试')
  } finally {
    window.clearTimeout(timer)
  }
}

