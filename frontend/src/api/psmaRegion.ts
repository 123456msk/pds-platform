import { ApiError } from './client'

export type GlandBounds = [[number, number], [number, number], [number, number]]
export interface PsmaNativePetMetadata {
  bounds?: GlandBounds
  mask_shape?: number[]
  mask_offset?: number[]
  slices: number[]
  default_slice: number
  width: number
  height: number
  spacing: [number, number]
  range?: [number, number]
  mri_to_pet_index: number[][] | null
  content_revision?: string | null
  affine_lps?: number[][] | null
  inferred_range?: boolean
}

export interface PsmaRegionMetadata {
  revision: string
  slices: number[]
  default_slice: number
  width: number
  height: number
  spacing: [number, number]
  crop_origin: [number, number]
  mri_full_fov: boolean
  mri_overlay_available: boolean
  mri_overlay_offset: [number, number, number]
  mri_content_revision?: string | null
  mri_affine_lps?: number[][] | null
  mri_window: [number, number]
  pet_range: [number, number]
  pet_full_range: [number, number]
  empty_signal: boolean
  intensity_label: string
  pet_full_fov: boolean
  native_pet?: PsmaNativePetMetadata | null
  local_volumes?: Record<string, string>
  overlay_shape?: number[]
  mri_bounds?: GlandBounds
  legacy_region?: boolean
}

export interface PsmaRegionFrame {
  slice: number
  mri: Float64Array
  pet: Float64Array
  mask: Uint8Array
  support: Uint8Array
}

export interface PsmaPetFrame {
  slice: number
  pixels: Float64Array
  window?: [number, number]
  mask?: Uint8Array
}

export function toNativePetIndex(meta: PsmaNativePetMetadata, point: number[]) {
  if (!meta.mri_to_pet_index || point.length !== 3 || !point.every(Number.isFinite)) return undefined
  const mapped = meta.mri_to_pet_index.slice(0, 3).map(row =>
    row[0] * point[0] + row[1] * point[1] + row[2] * point[2] + row[3])
  return mapped.length === 3 && mapped.every(Number.isFinite) ? mapped : undefined
}

const bytesPerPixel = 2 * Float64Array.BYTES_PER_ELEMENT + 2
const littleEndian = new Uint8Array(new Uint16Array([1]).buffer)[0] === 1

function regionalPath(examinationId: number, revision: string, slice?: number | string) {
  const suffix = slice === undefined ? '' : `/${slice}`
  return `/api/examinations/${examinationId}/hotspots/regional${suffix}?${new URLSearchParams({ revision })}`
}

async function readRegion<T>(path: string, signal: AbortSignal, read: (response: Response) => Promise<T>) {
  if (signal.aborted) throw new DOMException('区域影像请求已取消', 'AbortError')
  const request = new AbortController()
  const cancel = () => request.abort()
  signal.addEventListener('abort', cancel, { once: true })
  const timeout = window.setTimeout(cancel, 15000)
  try {
    const response = await fetch(path, { credentials: 'same-origin', cache: 'no-store', signal: request.signal })
    if (response.ok) return await read(response)
    const body = await response.json().catch(() => ({}))
    if (response.status === 401 && !request.signal.aborted) {
      window.dispatchEvent(new CustomEvent('pds:session-expired', { detail: response.headers.get('X-Session-Reason') || 'expired' }))
    }
    throw new ApiError(response.status, typeof body?.detail === 'string' ? body.detail : `区域影像读取失败（${response.status}）`)
  } catch (error) {
    if (signal.aborted || error instanceof ApiError) throw error
    throw new ApiError(0, '区域影像读取失败，请检查院内网络后重试')
  } finally {
    window.clearTimeout(timeout)
    signal.removeEventListener('abort', cancel)
  }
}

export function loadPsmaRegionMetadata(examinationId: number, revision: string, signal: AbortSignal) {
  return readRegion(regionalPath(examinationId, revision) + '&defer_range=true', signal, async response => {
    const metadata = await response.json() as PsmaRegionMetadata
    if (metadata.revision !== revision) throw new ApiError(409, '热力图已更新，请重新加载')
    if (typeof metadata.mri_full_fov !== 'boolean' || typeof metadata.pet_full_fov !== 'boolean') {
      return { ...metadata, mri_full_fov: false, pet_full_fov: false, mri_overlay_available: true,
        mri_overlay_offset: [-metadata.crop_origin[0], -metadata.crop_origin[1], 0] as [number, number, number],
        native_pet: null, legacy_region: true }
    }
    return metadata
  })
}

export function loadPsmaPetRange(examinationId: number, revision: string, signal: AbortSignal) {
  return readRegion(regionalPath(examinationId, revision, 'pet-range'), signal, async response => {
    const { range } = await response.json()
    if (!Array.isArray(range) || range.length !== 2 || !range.every(Number.isFinite) || range[0] >= range[1]) {
      throw new ApiError(422, '完整摄取范围不可读取，请重试')
    }
    return range as [number, number]
  })
}

function floats(buffer: ArrayBuffer, offset: number, count: number) {
  if (littleEndian) return new Float64Array(buffer, offset, count)
  const source = new DataView(buffer, offset, count * Float64Array.BYTES_PER_ELEMENT)
  return Float64Array.from({ length: count }, (_, index) => source.getFloat64(index * Float64Array.BYTES_PER_ELEMENT, true))
}

export function loadPsmaRegionFrame(examinationId: number, metadata: PsmaRegionMetadata, slice: number, signal: AbortSignal) {
  return readRegion(regionalPath(examinationId, metadata.revision, slice), signal, async response => {
    const data = await response.arrayBuffer()
    const count = metadata.width * metadata.height
    if (data.byteLength !== count * bytesPerPixel) throw new ApiError(422, '区域切片数据不完整，请重试')
    const floatBytes = count * Float64Array.BYTES_PER_ELEMENT
    return {
      slice,
      mri: floats(data, 0, count),
      pet: floats(data, floatBytes, count),
      mask: new Uint8Array(data, floatBytes * 2, count),
      support: new Uint8Array(data, floatBytes * 2 + count, count),
    }
  })
}

export function loadPsmaPetFrame(examinationId: number, revision: string, metadata: PsmaNativePetMetadata, slice: number, signal: AbortSignal): Promise<PsmaPetFrame> {
  const path = regionalPath(examinationId, revision, `pet/${slice}`) + (metadata.mask_offset ? '&contour=true' : '')
  return readRegion(path, signal, async response => {
    const data = await response.arrayBuffer()
    const count = metadata.width * metadata.height
    const floatBytes = count * Float64Array.BYTES_PER_ELEMENT
    if (data.byteLength !== floatBytes + (metadata.mask_offset ? count : 0)) throw new ApiError(422, 'PET 切片数据不完整，请重试')
    return { slice, pixels: floats(data, 0, count), mask: metadata.mask_offset ? new Uint8Array(data, floatBytes, count) : undefined }
  })
}
