/** A range-readable remote file. Each plane is lossless and bound to the header version. */
export interface NiftiReader {
  size: number
  slice(start: number, end: number): { arrayBuffer(): Promise<ArrayBuffer> }
  plane?(axis: number, index: number, frame: number, steps?: number[]): Promise<ArrayBuffer>
  sampled?(steps: number[], frame: number): Promise<ArrayBuffer>
}

export async function openRemoteNifti(source: string, signal: () => AbortSignal | undefined): Promise<NiftiReader> {
  const url = new URL(source, globalThis.location.origin)
  if (url.origin !== globalThis.location.origin || !url.pathname.startsWith('/api/')) throw new Error('影像地址必须来自当前平台')
  async function request(parameters: Record<string, string | number>) {
    const target = new URL(url)
    for (const [key, value] of Object.entries(parameters)) target.searchParams.set(key, String(value))
    const response = await fetch(target, { credentials: 'same-origin', signal: signal() })
    if (!response.ok) throw new Error(response.status === 401 ? 'SESSION_EXPIRED' : response.status === 409 ? '影像版本已变化，请重新打开' : `切片读取失败（${response.status}）`)
    return response
  }
  const response = await request({ reading: 'header' })
  const prefix = await response.arrayBuffer(), size = Number(response.headers.get('X-Nifti-Size'))
  const revision = response.headers.get('X-Nifti-Revision')
  if (!Number.isSafeInteger(size) || size < 352 || !revision) throw new Error('服务器未返回有效的按需影像头信息')
  const cache = new Map<string, ArrayBuffer>()
  let cacheBytes = 0
  async function cachedPlane(axis: number, index: number, frame: number, steps = [1, 1, 1]) {
    const key = `${axis}:${index}:${frame}:${steps.join(',')}`, existing = cache.get(key)
    if (existing) { cache.delete(key); cache.set(key, existing); return existing.slice(0) }
    const bytes = await (await request({ reading: 'plane', revision: revision!, axis, index, frame,
      step0: steps[0], step1: steps[1], step2: steps[2] })).arrayBuffer()
    // Keep only a small version-bound in-memory cache. Returning a copy prevents
    // worker transfer from detaching the cached buffer. No patient disk cache.
    if (bytes.byteLength <= 16 * 1024 * 1024) {
      cache.set(key, bytes); cacheBytes += bytes.byteLength
      while (cacheBytes > 16 * 1024 * 1024 || cache.size > 32) {
        const oldest = cache.keys().next().value!
        cacheBytes -= cache.get(oldest)!.byteLength; cache.delete(oldest)
      }
      return bytes.slice(0)
    }
    return bytes
  }
  return {
    size,
    slice: (start, end) => ({ arrayBuffer: async () => {
      start = Math.max(0, Math.min(size, start)); end = Math.max(start, Math.min(size, end))
      if (start === end) return new ArrayBuffer(0)
      if (end <= prefix.byteLength) return prefix.slice(start, end)
      const result = await (await request({ reading: 'range', revision, start, end })).arrayBuffer()
      if (result.byteLength !== end - start) throw new Error('影像字节范围不完整')
      return result
    } }),
    plane: cachedPlane,
    sampled: async (steps, frame) => (await request({ reading: 'volume', revision, frame,
      step0: steps[0], step1: steps[1], step2: steps[2] })).arrayBuffer(),
  }
}
