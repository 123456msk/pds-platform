import * as nifti from 'nifti-reader-js'
import type { ReadingFile, ReadingLoadOptions, ReadingPixels, ReadingVolume, Vec3, VolumeRequest } from './types'
import { voxelAffine } from './niftiGeometry'
import { prepareNiftiFile, readNiftiOrthogonalPlane } from './niftiCache'
import { DEFAULT_PIXEL_BUDGET, DEFAULT_TEXTURE_DIMENSION, intensityRange, planSampling } from './volumeBudget'

type Header = nifti.NIFTI1 | nifti.NIFTI2
type PixelConstructor = typeof Uint8Array | typeof Int16Array | typeof Uint16Array | typeof Float32Array
const READ_CHUNK_BYTES = 8 * 1024 * 1024
const FRAME_CACHE_BYTES = 64 * 1024 * 1024
const MAX_FRAME_BYTES = 48 * 1024 * 1024
const frames = new Map<string, ArrayBuffer>()
const inspections = new Map<string, Promise<Awaited<ReturnType<typeof readFile>>>>()
const cancelledRequests = new Set<number>()
let currentRequest = -1
const ensureCurrent = () => { if (cancelledRequests.has(currentRequest)) throw new DOMException('Cancelled', 'AbortError') }

/** Preparing a shared disk index continues when a slider request is superseded. */
function inspectFile(descriptor: ReadingFile) {
  const key = descriptor.cacheKey!
  let pending = inspections.get(key)
  if (!pending) {
    pending = readFile(descriptor).catch(error => { inspections.delete(key); throw error })
    inspections.set(key, pending)
  }
  return pending
}
async function readFile(descriptor: ReadingFile) {
  const file = await prepareNiftiFile(descriptor, descriptor.cacheKey!, progress => self.postMessage({ progress, cacheKey: descriptor.cacheKey }))
  self.postMessage({ prepared: { cacheKey: descriptor.cacheKey, size: file === descriptor.file ? 0 : file.size } })
  const prefix = new Uint8Array(await file.slice(0, 544).arrayBuffer())
  if (prefix.byteLength < 352 || !nifti.isNIFTI(prefix.buffer)) throw new Error('文件不是有效的 NIfTI 影像')
  const view = new DataView(prefix.buffer)
  const headerBytes = view.getInt32(0, true) === 348 || view.getInt32(0, false) === 348 ? 348 : 540
  // Header extensions can be arbitrarily large; only the fixed header is needed here.
  prefix[headerBytes] = 0
  const header = nifti.readHeader(prefix.buffer)
  const dimensions = header.dims.slice(1, 4).map(value => Math.max(1, value)) as Vec3
  if (!dimensions.every(value => Number.isSafeInteger(value) && value > 0)) throw new Error('NIfTI 影像尺寸无效')
  const volumeCount = Math.max(1, header.dims[4] || 1)
  if (header.dims.slice(5, header.dims[0] + 1).some(value => value > 1)) throw new Error('暂不支持超过四维的 NIfTI，请先拆分序列')
  const voxelCount = dimensions.reduce((a, b) => a * b, 1)
  const bytesPerVoxel = header.numBitsPerVoxel / 8
  if (![2, 4, 8, 16, 64, 256, 512, 768].includes(header.datatypeCode)) throw new Error(`不支持此 NIfTI 像素类型（${header.datatypeCode}）`)
  const expectedEnd = header.vox_offset + voxelCount * bytesPerVoxel * volumeCount
  if (!Number.isSafeInteger(expectedEnd) || header.vox_offset < headerBytes || expectedEnd > file.size) throw new Error('NIfTI 像素数据不完整或尺寸无效')
  const affine = voxelAffine(header, prefix.buffer, dimensions)
  const unit = (header.xyzt_units & 7) === 1 ? 1000 : (header.xyzt_units & 7) === 3 ? 0.001 : 1
  const origin: Vec3 = [-affine[0][3] * unit, -affine[1][3] * unit, affine[2][3] * unit]
  const spacing: Vec3 = [0, 0, 0]
  const direction = [] as number[]
  for (let axis = 0; axis < 3; axis++) {
    const column = [-affine[0][axis] * unit, -affine[1][axis] * unit, affine[2][axis] * unit]
    spacing[axis] = Math.hypot(...column)
    if (!Number.isFinite(spacing[axis]) || spacing[axis] <= 0) throw new Error('NIfTI 空间矩阵无效')
    direction.push(...column.map(value => value / spacing[axis]))
  }
  if (![...origin, ...direction].every(Number.isFinite)) throw new Error('NIfTI 空间矩阵无效')
  for (let a = 0; a < 3; a++) for (let b = a + 1; b < 3; b++) {
    const dot = [0, 1, 2].reduce((sum, i) => sum + direction[a * 3 + i] * direction[b * 3 + i], 0)
    if (Math.abs(dot) > 0.001) throw new Error('影像含剪切空间矩阵，请先重采样为正交体数据')
  }
  return { key: descriptor.cacheKey!, file, header, dimensions, volumeCount, voxelCount, bytesPerVoxel, origin, spacing, direction: direction as ReadingVolume['direction'] }
}

function pixelType(header: Header): PixelConstructor {
  const unscaled = (!header.scl_slope || header.scl_slope === 1) && (!header.scl_slope || !header.scl_inter)
  if (unscaled) {
    if (header.datatypeCode === 2) return Uint8Array
    if (header.datatypeCode === 4) return Int16Array
    if (header.datatypeCode === 512) return Uint16Array
  }
  return Float32Array
}
function readValue(view: DataView, offset: number, header: Header) {
  const little = header.littleEndian
  switch (header.datatypeCode) {
    case 2: return view.getUint8(offset)
    case 4: return view.getInt16(offset, little)
    case 8: return view.getInt32(offset, little)
    case 16: return view.getFloat32(offset, little)
    case 64: return view.getFloat64(offset, little)
    case 256: return view.getInt8(offset)
    case 512: return view.getUint16(offset, little)
    case 768: return view.getUint32(offset, little)
    default: throw new Error('不支持此像素类型')
  }
}

async function frameBytes(info: Awaited<ReturnType<typeof inspectFile>>, frameIndex: number) {
  const key = `${info.key}:${frameIndex}`, size = info.voxelCount * info.bytesPerVoxel
  if (size > MAX_FRAME_BYTES) return undefined
  let result = frames.get(key)
  if (!result) {
    const start = info.header.vox_offset + frameIndex * size
    result = await info.file.slice(start, start + size).arrayBuffer(); ensureCurrent()
  }
  frames.delete(key); frames.set(key, result)
  let bytes = [...frames.values()].reduce((sum, buffer) => sum + buffer.byteLength, 0)
  for (const [oldKey, buffer] of frames) {
    if (bytes <= FRAME_CACHE_BYTES) break
    bytes -= buffer.byteLength; frames.delete(oldKey)
  }
  return result
}
async function decodeSelection(info: Awaited<ReturnType<typeof inspectFile>>, options: ReadingLoadOptions, forcedStrides?: Vec3, maskBytes = 0): Promise<ReadingVolume> {
  ensureCurrent()
  const { file, header, dimensions: originalDimensions, spacing, origin, direction, volumeCount, voxelCount, bytesPerVoxel } = info
  const mode = options.mode ?? 'volume'
  const sliceAxis = options.sliceAxis ?? 2
  const axes = mode === 'slice' ? [0, 1, 2].filter(axis => axis !== sliceAxis).concat(sliceAxis) : [0, 1, 2]
  const frameIndex = Math.max(0, Math.min(volumeCount - 1, Math.trunc(options.frameIndex ?? 0)))
  const sliceIndex = Math.max(0, Math.min(originalDimensions[sliceAxis] - 1, Math.trunc(options.sliceIndex ?? originalDimensions[sliceAxis] / 2)))
  const targetShape = axes.map((axis, index) => mode === 'slice' && index === 2 ? 1 : originalDimensions[axis]) as Vec3
  const planeSpacing = axes.map(axis => spacing[axis]) as Vec3
  const planeDirection = axes.flatMap(axis => direction.slice(axis * 3, axis * 3 + 3)) as ReadingVolume['direction']
  const Constructor = pixelType(header)
  // Include independent binary layers, the optional patient labelmap, and one temporary decoded mask.
  const strides = forcedStrides ?? planSampling(targetShape, planeSpacing, Math.max(4, Constructor.BYTES_PER_ELEMENT) + maskBytes + (maskBytes ? 4 : 0), options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, mode === 'slice' ? 16384 : options.maxTextureDimension ?? DEFAULT_TEXTURE_DIMENSION)
  if (mode === 'volume' && options.nativeSliceIfPreview && strides.some(value => value > 1)) return decodeSelection(info, { ...options, mode: 'slice', nativeSliceIfPreview: false }, undefined, maskBytes)
  const dimensions = targetShape.map((size, axis) => Math.ceil(size / strides[axis])) as Vec3
  const count = dimensions.reduce((a, b) => a * b, 1)
  const frameStart = header.vox_offset + frameIndex * voxelCount * bytesPerVoxel
  const selectionStart = frameStart + (mode === 'slice' ? sliceIndex * [1, originalDimensions[0], originalDimensions[0] * originalDimensions[1]][sliceAxis] * bytesPerVoxel : 0)
  const slope = Number.isFinite(header.scl_slope) && header.scl_slope !== 0 ? header.scl_slope : 1
  const intercept = header.scl_slope && Number.isFinite(header.scl_inter) ? header.scl_inter : 0
  const native = header.littleEndian && slope === 1 && intercept === 0 &&
    ((header.datatypeCode === 2 && Constructor === Uint8Array) || (header.datatypeCode === 4 && Constructor === Int16Array) ||
      (header.datatypeCode === 512 && Constructor === Uint16Array) || (header.datatypeCode === 16 && Constructor === Float32Array))
  let pixels: ReadingPixels
  const frame = await frameBytes(info, frameIndex)
  const indexed = mode === 'slice' && sliceAxis !== 2 && !frame && strides.every(value => value === 1) && count * bytesPerVoxel <= Math.min(options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, 16 * 1024 * 1024)
    ? await readNiftiOrthogonalPlane(info.key, { file, offset: header.vox_offset, dimensions: originalDimensions, bytesPerVoxel, frameIndex }, sliceAxis, sliceIndex,
      size => self.postMessage({ indexed: { cacheKey: info.key, size } })) : undefined
  if (indexed) self.postMessage({ indexed: { cacheKey: info.key, size: indexed.size } })
  ensureCurrent()
  if (indexed) {
    if (native && strides.every(value => value === 1)) pixels = new Constructor(indexed.bytes)
    else {
      pixels = new Constructor(count)
      const view = new DataView(indexed.bytes), width = targetShape[0]
      for (let y = 0; y < dimensions[1]; y++) for (let x = 0; x < dimensions[0]; x++) {
        const value = readValue(view, (x * strides[0] + width * y * strides[1]) * bytesPerVoxel, header) * slope + intercept
        pixels[x + dimensions[0] * y] = Number.isFinite(value) ? value : 0
      }
    }
  } else if (native && strides.every(value => value === 1) && (mode === 'volume' || sliceAxis === 2)) {
    // This one allocation becomes Cornerstone's pixel buffer, without Float32 expansion.
    pixels = new Constructor(frame ? frame.slice(selectionStart - frameStart, selectionStart - frameStart + count * bytesPerVoxel)
      : await file.slice(selectionStart, selectionStart + count * bytesPerVoxel).arrayBuffer())
    ensureCurrent()
  } else if (mode === 'slice' && sliceAxis === 1 && !frame) {
    pixels = new Constructor(count)
    // Coronal planes need one contiguous source row per z, rather than reading all skipped rows.
    const rowBytes = originalDimensions[0] * bytesPerVoxel
    for (let base = 0; base < dimensions[1]; base += 32) {
      ensureCurrent()
      const rows = await Promise.all(Array.from({ length: Math.min(32, dimensions[1] - base) }, (_, row) => {
        const z = (base + row) * strides[1], start = frameStart + (sliceIndex + originalDimensions[1] * z) * rowBytes
        return file.slice(start, start + rowBytes).arrayBuffer()
      }))
      ensureCurrent()
      for (let row = 0; row < rows.length; row++) {
        const block = new DataView(rows[row])
        for (let x = 0; x < dimensions[0]; x++) {
          const value = readValue(block, x * strides[0] * bytesPerVoxel, header) * slope + intercept
          pixels[x + dimensions[0] * (base + row)] = Number.isFinite(value) ? value : 0
        }
      }
    }
  } else if (mode === 'slice' && sliceAxis === 0 && !frame && originalDimensions[0] * originalDimensions[1] * bytesPerVoxel <= READ_CHUNK_BYTES) {
    pixels = new Constructor(count)
    const slabBytes = originalDimensions[0] * originalDimensions[1] * bytesPerVoxel
    const batch = Math.max(1, Math.floor(READ_CHUNK_BYTES / slabBytes))
    // Parallel, bounded 8 MiB slabs amortize file I/O without allocating an entire large frame.
    for (let base = 0; base < dimensions[1]; base += batch) {
      ensureCurrent()
      const slabs = await Promise.all(Array.from({ length: Math.min(batch, dimensions[1] - base) }, (_, slab) => {
        const start = frameStart + (base + slab) * strides[1] * slabBytes
        return file.slice(start, start + slabBytes).arrayBuffer()
      }))
      ensureCurrent()
      for (let slab = 0; slab < slabs.length; slab++) {
        const block = new DataView(slabs[slab])
        for (let y = 0; y < dimensions[0]; y++) {
          const value = readValue(block, (sliceIndex + originalDimensions[0] * y * strides[0]) * bytesPerVoxel, header) * slope + intercept
          pixels[y + dimensions[0] * (base + slab)] = Number.isFinite(value) ? value : 0
        }
      }
    }
  } else {
    pixels = new Constructor(count)
    let ox = 0, oy = 0, oz = 0, outputIndex = 0
    const rawOffset = () => {
      const point = [0, 0, 0]
      point[axes[0]] = ox * strides[0]; point[axes[1]] = oy * strides[1]
      point[axes[2]] = mode === 'slice' ? sliceIndex : oz * strides[2]
      return frameStart + (point[0] + originalDimensions[0] * (point[1] + originalDimensions[1] * point[2])) * bytesPerVoxel
    }
    const frameView = frame ? new DataView(frame) : undefined
    while (outputIndex < count) {
      ensureCurrent()
      const start = rawOffset()
      const end = frame ? frameStart + frame.byteLength : Math.min(frameStart + voxelCount * bytesPerVoxel, start + READ_CHUNK_BYTES)
      const block = frameView ?? new DataView(await file.slice(start, end).arrayBuffer())
      ensureCurrent()
      while (outputIndex < count && rawOffset() + bytesPerVoxel <= end) {
        const value = readValue(block, rawOffset() - (frame ? frameStart : start), header) * slope + intercept
        pixels[outputIndex++] = Number.isFinite(value) ? value : 0
        if (++ox === dimensions[0]) { ox = 0; if (++oy === dimensions[1]) { oy = 0; oz++ } }
      }
    }
  }
  const displayOrigin = [...origin] as Vec3
  if (mode === 'slice') for (let axis = 0; axis < 3; axis++) displayOrigin[axis] += direction[sliceAxis * 3 + axis] * spacing[sliceAxis] * sliceIndex
  const preview = strides.some(value => value > 1) ? {
    originalDimensions: [...originalDimensions] as Vec3, displayDimensions: [...dimensions] as Vec3, strides: [...strides] as Vec3,
    reason: mode === 'slice' ? '此切片超过显示预算，当前为只读预览' : '为保证流畅，三平面使用降采样预览；切回单窗可查看原始像素',
  } : undefined
  return { dimensions, originalDimensions, spacing: planeSpacing.map((value, axis) => value * strides[axis]) as Vec3, origin: displayOrigin, direction: planeDirection,
    pixels, mode, frameIndex, sliceIndex: mode === 'slice' ? sliceIndex : undefined, sliceAxis: mode === 'slice' ? sliceAxis : undefined, preview, volumeCount, spatialVerified: (info.header.qform_code > 0 || info.header.sform_code > 0) && [1,2,3].includes(info.header.xyzt_units & 7), ...intensityRange(pixels) }
}

async function decode(request: VolumeRequest, options: ReadingLoadOptions) {
    const info = await inspectFile(request.image)
    ensureCurrent()
    const hasPatientLabels = request.masks.some(mask => !mask.id && ['wg', 'pz', 'tz'].includes(mask.zone))
    const result = await decodeSelection(info, options, undefined, request.masks.length + (hasPatientLabels ? 1 : 0))
    let labels: Uint8Array | undefined
    const maskLayers: { id: string; pixels: Uint8Array }[] = []
    if (request.masks.length) {
      if (hasPatientLabels) labels = new Uint8Array(result.pixels.length)
      const ordered = [...request.masks].sort((a, b) => ['wg', 'pz', 'tz'].indexOf(a.zone) - ['wg', 'pz', 'tz'].indexOf(b.zone))
      for (const descriptor of ordered) {
        ensureCurrent()
        const zone = descriptor.zone
        const maskInfo = await inspectFile(descriptor)
        ensureCurrent()
        if(!result.spatialVerified||!(maskInfo.header.qform_code>0||maskInfo.header.sform_code>0)||![1,2,3].includes(maskInfo.header.xyzt_units&7))throw new Error('影像或掩膜缺少明确的空间坐标或单位，无法验证叠加位置')
        if (maskInfo.volumeCount !== 1 || maskInfo.dimensions.some((v, i) => v !== info.dimensions[i]) ||
          maskInfo.spacing.some((v, i) => Math.abs(v - info.spacing[i]) > 0.001) || maskInfo.origin.some((v, i) => Math.abs(v - info.origin[i]) > 0.01) ||
          maskInfo.direction.some((v, i) => Math.abs(v - info.direction[i]) > 0.001)) throw new Error(`${zone.toUpperCase()} 掩膜与影像空间坐标不一致，已停止叠加`)
        const mask = await decodeSelection(maskInfo, { ...options, mode: result.mode, sliceIndex: result.sliceIndex, frameIndex: 0, nativeSliceIfPreview: false }, result.preview?.strides ?? [1, 1, 1])
        const label = zone === 'wg' ? 1 : zone === 'pz' ? 2 : 3
        const patientZone = !descriptor.id && ['wg', 'pz', 'tz'].includes(zone)
        const pixels = new Uint8Array(result.pixels.length)
        for (let index = 0; index < pixels.length; index++) if (patientZone ? mask.pixels[index] > 0 : mask.pixels[index] !== 0) {
          pixels[index] = 1
          if (labels && patientZone) labels[index] = label
        }
        maskLayers.push({ id: descriptor.id || zone, pixels })
      }
    }
    return { ...result, labels, maskLayers: maskLayers.length ? maskLayers : undefined }
}
type Job = { id: number; request: VolumeRequest; options: ReadingLoadOptions }
const queue: Job[] = []
let running = false
async function drain() {
  if (running) return
  running = true
  while (queue.length) {
    const job = queue.shift()!
    currentRequest = job.id
    try {
      ensureCurrent()
      const volume = await decode(job.request, job.options)
      ensureCurrent()
      const transfer: Transferable[] = [volume.pixels.buffer]
      if (volume.labels) transfer.push(volume.labels.buffer)
      if (volume.maskLayers) for (const layer of volume.maskLayers) transfer.push(layer.pixels.buffer)
      self.postMessage({ id: job.id, volume }, { transfer })
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') self.postMessage({ id: job.id, cancelled: true })
      else self.postMessage({ id: job.id, error: error instanceof Error ? error.message : '影像解码失败' })
    } finally { cancelledRequests.delete(job.id) }
  }
  currentRequest = -1; running = false
  self.postMessage({ idle: true })
}
self.onmessage = ({ data }: MessageEvent<Partial<Job> & { cancel?: number }>) => {
  if (data.cancel !== undefined) { cancelledRequests.add(data.cancel); return }
  if (!data.request || !data.options) return
  queue.push({ id: data.id ?? 0, request: data.request, options: data.options })
  void drain()
}
