import { dicomGeometry, readDicomHeader, type DicomHeader } from './externalHeaders'
import type { ReadingVolume, Vec3 } from './types'
import { intensityRange, planSampling } from './volumeBudget'
import { decodeDicomPixels, releaseDicomPixelWorkers } from './dicomPixelPool'
import { loadStagedDicom, clearDicomStages, supportsDicomStaging } from './dicomStage'
import { randomId } from '../randomId'

export interface LocalDicomOptions {
  signal: AbortSignal
  frameIndex: number
  mode?: 'slice' | 'volume'
  sliceIndex?: number
  sliceAxis?: 0 | 1 | 2
  nativeSliceIfPreview?: boolean
  maxPixelBytes: number
  maxTextureDimension: number
  cacheKey?: string
}
const headers = new WeakMap<File, Promise<DicomHeader>>()
const geometries = new WeakMap<File[], Promise<{ metadata: DicomHeader[]; geometry: ReturnType<typeof dicomGeometry> }>>()
const frameIds = new WeakMap<File[], string>()
const frames = new Map<string, ReadingVolume>()
const MAX_FRAME_BYTES = 48 * 1024 * 1024, FRAME_CACHE_BYTES = 64 * 1024 * 1024
export function clearDicomFrameCache() { frames.clear(); clearDicomStages(); releaseDicomPixelWorkers() }
const cancelled = (signal: AbortSignal) => { if (signal.aborted) throw new DOMException('Cancelled', 'AbortError') }
/** Release idle codec workers; an in-flight decode completes before its worker is released. */
export const releaseIdleDicomWorkers = releaseDicomPixelWorkers
export async function prepareDicomDecoder() { return { decodeDicomPixels } }
async function header(file: File) {
  let result = headers.get(file)
  if (!result) { result = readDicomHeader(file); headers.set(file, result) }
  return result
}

/** Decode real DICOM pixels with the official worker codecs; never stack all source frames in RAM. */
export async function decodeLocalDicom(files: File[], options: LocalDicomOptions): Promise<ReadingVolume> {
  cancelled(options.signal)
  let prepared = geometries.get(files)
  if (!prepared) {
    prepared = (async () => {
      const metadata: DicomHeader[] = []
      for (const file of files) metadata.push(await header(file))
      return { metadata, geometry: dicomGeometry(metadata) }
    })()
    geometries.set(files, prepared)
  }
  const { metadata, geometry } = await prepared
  cancelled(options.signal)
  const originalDimensions = geometry.dimensions
  const frameIndex = Math.max(0, Math.min(geometry.volumes.length - 1, Math.floor(options.frameIndex || 0)))
  const source = geometry.volumes[frameIndex]!, mode = options.mode || 'volume'
  if (mode === 'slice' && options.sliceAxis !== undefined && options.sliceAxis !== 2) {
    const axis = options.sliceAxis, axes = [0, 1, 2].filter(value => value !== axis).concat(axis)
    const index = Math.max(0, Math.min(originalDimensions[axis] - 1, Math.floor(options.sliceIndex ?? originalDimensions[axis] / 2)))
    const dimensions: Vec3 = [originalDimensions[axes[0]], originalDimensions[axes[1]], 1]
    if (dimensions[0] * dimensions[1] * 4 > options.maxPixelBytes) throw new Error('当前重建切面超过二维显示预算')
    if (!frameIds.has(files)) frameIds.set(files, randomId())
    const key = `${frameIds.get(files)}:${frameIndex}`
    const frameBytes = originalDimensions.reduce((total, value) => total * value, 4)
    if (frameBytes > MAX_FRAME_BYTES && supportsDicomStaging()) {
      return loadStagedDicom(`${options.cacheKey||frameIds.get(files)}:${frameIndex}`,files,metadata,geometry,frameIndex,options,options.signal)
    }
    let native = frames.get(key)
    if (!native && frameBytes <= MAX_FRAME_BYTES) {
      native = await decodeLocalDicom(files, { ...options, mode: 'volume', sliceAxis: 2, maxPixelBytes: MAX_FRAME_BYTES,
        maxTextureDimension: Math.max(...originalDimensions), nativeSliceIfPreview: false })
      frames.set(key, native)
      let bytes = [...frames.values()].reduce((sum, frame) => sum + frame.pixels.byteLength, 0)
      for (const [oldKey, frame] of frames) { if (bytes <= FRAME_CACHE_BYTES) break; bytes -= frame.pixels.byteLength; frames.delete(oldKey) }
    } else if (native) { frames.delete(key); frames.set(key, native) }
    const pixels = new Float32Array(dimensions[0] * dimensions[1])
    let windowLow = native?.windowLow, windowHigh = native?.windowHigh
    if (native) {
      for (let y = 0; y < dimensions[1]; y++) for (let x = 0; x < dimensions[0]; x++) {
        const point = [0, 0, 0]; point[axis] = index; point[axes[0]] = x; point[axes[1]] = y
        pixels[x + dimensions[0] * y] = native.pixels[point[0] + originalDimensions[0] * (point[1] + originalDimensions[1] * point[2])]
      }
    } else {
      // Large frames stay bounded: decode one original axial slice, extract its row/column, then release it.
      for (let z = 0; z < originalDimensions[2]; z++) {
        cancelled(options.signal)
        const slab = await decodeLocalDicom(files, { ...options, mode: 'slice', sliceAxis: 2, sliceIndex: z })
        windowLow ??= slab.windowLow; windowHigh ??= slab.windowHigh
        for (let x = 0; x < dimensions[0]; x++) pixels[x + dimensions[0] * z] = axis === 1
          ? slab.pixels[x + originalDimensions[0] * index] : slab.pixels[index + originalDimensions[0] * x]
      }
    }
    const origin = geometry.origin.map((value, world) => value + geometry.direction[axis * 3 + world] * geometry.spacing[axis] * index) as Vec3
    return { spatialVerified: geometry.spatial, dimensions, originalDimensions, pixels, mode: 'slice', sliceAxis: axis, sliceIndex: index, frameIndex,
      spacing: axes.map(value => geometry.spacing[value]) as Vec3, origin,
      direction: axes.flatMap(value => geometry.direction.slice(value * 3, value * 3 + 3)) as ReadingVolume['direction'],
      volumeCount: geometry.volumes.length, ...intensityRange(pixels), windowLow: windowLow!, windowHigh: windowHigh! }
  }
  const sliceIndex = Math.max(0, Math.min(source.length - 1, Math.floor(options.sliceIndex ?? source.length / 2)))
  const target: Vec3 = mode === 'slice' ? [originalDimensions[0], originalDimensions[1], 1] : [...originalDimensions]
  const strides: Vec3 = mode === 'volume' ? planSampling(target, geometry.spacing, 4, options.maxPixelBytes, options.maxTextureDimension) : [1, 1, 1]
  if (mode === 'volume' && options.nativeSliceIfPreview && strides.some(value => value > 1)) {
    return decodeLocalDicom(files, { ...options, mode: 'slice', nativeSliceIfPreview: false })
  }
  const dimensions = target.map((size, axis) => Math.ceil(size / strides[axis]!)) as Vec3
  if (mode === 'slice' && (dimensions[0] * dimensions[1] * 4 > options.maxPixelBytes || Math.max(dimensions[0], dimensions[1]) > 16384)) throw new Error('单张 DICOM 图像超过显示预算，请使用桌面阅片软件')
  const pixels = new Float32Array(dimensions[0] * dimensions[1] * dimensions[2])
  let min = Infinity, max = -Infinity, windowLow = NaN, windowHigh = NaN
  for (let z = 0; z < dimensions[2]; z++) {
    cancelled(options.signal)
    const selection = source[mode === 'slice' ? sliceIndex : z * strides[2]]!
    const file = files[selection.fileIndex]!
    try {
      const image = await decodeDicomPixels(file, selection.frame, metadata[selection.fileIndex]!.syntax, options.signal)
      cancelled(options.signal)
      if (image.columns !== originalDimensions[0] || image.rows !== originalDimensions[1]) throw new Error('DICOM 解码尺寸或像素类型与头信息不一致')
      const raw = image.pixels
      if (raw.length !== originalDimensions[0] * originalDimensions[1]) throw new Error('DICOM 解码像素数量不完整')
      for (let y = 0; y < dimensions[1]; y++) for (let x = 0; x < dimensions[0]; x++) {
        const value = raw[y * strides[1] * originalDimensions[0] + x * strides[0]]!
        if (!Number.isFinite(value)) throw new Error('DICOM 含无效像素数值')
        pixels[x + dimensions[0] * (y + dimensions[1] * z)] = value
        min = Math.min(min, value); max = Math.max(max, value)
      }
      const center = image.windowCenter, width = image.windowWidth
      if (!Number.isFinite(windowLow) && Number.isFinite(center) && Number.isFinite(width) && width! > 0) {
        windowLow = center! - width! / 2; windowHigh = center! + width! / 2
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') throw error
      const reason = error instanceof Error ? error.message : String((error as { error?: { message?: string } })?.error?.message || '像素解码失败')
      throw new Error(`${file.name}：${reason}（传输语法 ${metadata[selection.fileIndex]!.syntax}）`)
    }
  }
  if (!Number.isFinite(windowLow)) { windowLow = min; windowHigh = Math.max(min + 1, max) }
  const preview = mode === 'volume' && strides.some(value => value > 1) ? {
    originalDimensions, displayDimensions: dimensions, strides, reason: '为控制三维显示内存使用了降采样预览；切换单窗可查看原始分辨率切片',
  } : undefined
  return { spatialVerified: geometry.spatial, dimensions, originalDimensions, pixels, mode, frameIndex, sliceIndex: mode === 'slice' ? sliceIndex : undefined, sliceAxis: mode === 'slice' ? 2 : undefined,
    spacing: geometry.spacing.map((value, axis) => value * strides[axis]!) as Vec3,
    origin: mode === 'slice' ? [...source[sliceIndex]!.position] as Vec3 : geometry.origin,
    direction: geometry.direction, volumeCount: geometry.volumes.length, min, max, windowLow, windowHigh, preview }
}
