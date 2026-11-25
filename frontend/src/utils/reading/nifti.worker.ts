import * as nifti from 'nifti-reader-js'
import { openRemoteNifti, type NiftiReader } from './remoteNifti'
import type { ReadingFile, ReadingLoadOptions, ReadingPixels, ReadingVolume, Vec3, VolumeRequest } from './types'
import { voxelAffine } from './niftiGeometry'
import { prepareIndexedReadingFile, prepareNiftiFile, readNiftiOrthogonalPlane } from './niftiCache'
import { IndexedNiftiUnavailable } from './indexedNiftiStore'
import { MAX_INDEXED_ORTHOGONAL_FRAME_BYTES, readIndexedOrthogonalPlane } from './orthogonalCache'
import { DEFAULT_PIXEL_BUDGET, DEFAULT_TEXTURE_DIMENSION, intensityRange, planSampling } from './volumeBudget'

type Header = nifti.NIFTI1 | nifti.NIFTI2
type PixelConstructor = typeof Uint8Array | typeof Int16Array | typeof Uint16Array | typeof Float32Array | typeof Float64Array
const READ_CHUNK_BYTES = 8 * 1024 * 1024
const rawPixelTypes: Record<number, typeof Uint8Array | typeof Int8Array | typeof Int16Array | typeof Uint16Array |
  typeof Int32Array | typeof Uint32Array | typeof Float32Array | typeof Float64Array> = {
  2: Uint8Array, 4: Int16Array, 8: Int32Array, 16: Float32Array, 64: Float64Array,
  256: Int8Array, 512: Uint16Array, 768: Uint32Array,
}
const inspections = new Map<string, Promise<Awaited<ReturnType<typeof readFile>>>>()
const remoteOrthogonalReaders = new Map<string, Promise<NiftiReader>>()
const cancelledRequests = new Set<number>()
let currentRequest = -1
let networkController: AbortController | undefined
const ensureCurrent = () => { if (cancelledRequests.has(currentRequest) || networkController?.signal.aborted) throw new DOMException('Cancelled', 'AbortError') }

// A failed sibling must settle before drain advances to another request. Readers
// share this worker's current request and must never inherit the next job's signal.
async function completeBatch<T>(pending: Promise<T>[]): Promise<T[]> {
  const controller = networkController
  try { return await Promise.all(pending) }
  catch (error) {
    controller?.abort()
    await Promise.allSettled(pending)
    throw error
  }
}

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
  const progress = (value: { loaded: number; total?: number }) => self.postMessage({ progress: value, cacheKey: descriptor.cacheKey })
  const remote = descriptor.streamable && descriptor.url && !descriptor.file ? descriptor.url : undefined
  const openRemote = () => openRemoteNifti(remote!, () => networkController?.signal)
  let file: NiftiReader
  if (descriptor.indexedStaging) {
    try { file = await prepareIndexedReadingFile(descriptor, descriptor.cacheKey!, progress) }
    catch (error) {
      if (!(error instanceof IndexedNiftiUnavailable) || !remote) throw error
      ensureCurrent()
      self.postMessage({ remoteFallback: true })
      file = await openRemote()
    }
  } else {
    file = remote ? await openRemote() : await prepareNiftiFile(descriptor, descriptor.cacheKey!, progress)
  }
  self.postMessage({ prepared: { cacheKey: descriptor.cacheKey, size: file.plane || file === descriptor.file ? 0 : file.size } })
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
  return { key: descriptor.cacheKey!, scope: descriptor.cacheScope, indexedStaging: descriptor.indexedStaging && !file.plane && file !== descriptor.file, remote,
    file, header, dimensions, volumeCount, voxelCount, bytesPerVoxel, origin, spacing, direction: direction as ReadingVolume['direction'] }
}

async function serverOrthogonalReader(key: string, url: string) {
  let pending = remoteOrthogonalReaders.get(key)
  if (!pending) {
    self.postMessage({ remoteFallback: true })
    pending = openRemoteNifti(url, () => networkController?.signal).catch(error => {
      remoteOrthogonalReaders.delete(key)
      throw error
    })
    remoteOrthogonalReaders.set(key, pending)
  }
  return pending
}

function pixelType(header: Header): PixelConstructor {
  const unscaled = (!header.scl_slope || header.scl_slope === 1) && (!header.scl_slope || !header.scl_inter)
  if (unscaled) {
    if (header.datatypeCode === 2) return Uint8Array
    if (header.datatypeCode === 4) return Int16Array
    if (header.datatypeCode === 512) return Uint16Array
  }
  return unscaled && header.datatypeCode === 16 ? Float32Array : Float64Array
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

async function decodeSelection(info: Awaited<ReturnType<typeof inspectFile>>, options: ReadingLoadOptions, forcedStrides?: Vec3, maskBytes = 0): Promise<Omit<ReadingVolume, 'min' | 'max' | 'windowLow' | 'windowHigh'>> {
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
  // Include binary layers, the patient labelmap, and two temporary Float64 masks.
  const strides = forcedStrides ?? (mode === 'slice' ? (options.previewSlice && file.plane
    ? targetShape.map(size => Math.max(1, Math.ceil(size / 256))) as Vec3 : [1, 1, 1] as Vec3)
    : planSampling(targetShape, planeSpacing, Math.max(4, Constructor.BYTES_PER_ELEMENT) + maskBytes + (maskBytes ? 16 : 0), options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, options.maxTextureDimension ?? DEFAULT_TEXTURE_DIMENSION))
  if (mode === 'volume' && options.nativeSliceIfPreview && strides.some(value => value > 1)) return decodeSelection(info, { ...options, mode: 'slice', nativeSliceIfPreview: false }, undefined, maskBytes)
  const dimensions = targetShape.map((size, axis) => Math.ceil(size / strides[axis])) as Vec3
  const count = dimensions.reduce((a, b) => a * b, 1)
  const frameStart = header.vox_offset + frameIndex * voxelCount * bytesPerVoxel
  const selectionStart = frameStart + (mode === 'slice' ? sliceIndex * [1, originalDimensions[0], originalDimensions[0] * originalDimensions[1]][sliceAxis] * bytesPerVoxel : 0)
  const selectionEnd = mode === 'slice' && sliceAxis === 2 ? selectionStart + originalDimensions[0] * originalDimensions[1] * bytesPerVoxel : frameStart + voxelCount * bytesPerVoxel
  const slope = Number.isFinite(header.scl_slope) && header.scl_slope !== 0 ? header.scl_slope : 1
  const intercept = header.scl_slope && Number.isFinite(header.scl_inter) ? header.scl_inter : 0
  const native = header.littleEndian && slope === 1 && intercept === 0 &&
    ((header.datatypeCode === 2 && Constructor === Uint8Array) || (header.datatypeCode === 4 && Constructor === Int16Array) ||
      (header.datatypeCode === 512 && Constructor === Uint16Array) || (header.datatypeCode === 16 && Constructor === Float32Array))
  let pixels: ReadingPixels
  if (mode === 'volume' && file.sampled) {
    const bytes = await file.sampled(strides, frameIndex)
    ensureCurrent()
    if (bytes.byteLength !== count * bytesPerVoxel) throw new Error('三维预览像素长度不匹配')
    pixels = new Constructor(count)
    const view = new DataView(bytes)
    for (let i = 0; i < count; i++) {
      const value = readValue(view, i * bytesPerVoxel, header) * slope + intercept
      pixels[i] = Number.isFinite(value) ? value : 0
    }
  } else {
  // Axial scrolling reads one plane, including small files. Keeping a complete frame
  // per viewport used to read tens of MiB before the first sub-MiB slice and retain
  // three copies in MPR; orthogonal planes use the bounded disk-backed brick cache.
  const nativeSteps = [1, 1, 1]
  axes.forEach((axis, i) => { nativeSteps[axis] = strides[i] })
  let remotePlane = mode === 'slice' && !!file.plane
  let indexed: { bytes: ArrayBuffer; size: number } | undefined
  if (mode === 'slice' && file.plane) {
    indexed = { bytes: await file.plane(sliceAxis, sliceIndex, frameIndex, nativeSteps), size: 0 }
  } else if (mode === 'slice' && sliceAxis !== 2 && strides.every(value => value === 1) && count * bytesPerVoxel <= Math.min(options.maxPixelBytes ?? DEFAULT_PIXEL_BUDGET, 16 * 1024 * 1024)) {
    const frame = { file, offset: header.vox_offset, dimensions: originalDimensions, bytesPerVoxel, frameIndex }
    if (info.indexedStaging) {
      if (voxelCount * bytesPerVoxel <= MAX_INDEXED_ORTHOGONAL_FRAME_BYTES) {
        indexed = await readIndexedOrthogonalPlane(info.key, frame, sliceAxis, sliceIndex, info.scope)
      }
    } else {
      indexed = await readNiftiOrthogonalPlane(info.key, frame, sliceAxis, sliceIndex, size => self.postMessage({ indexed: { cacheKey: info.key, size } }))
    }
  }
  // Large orthogonal brick stores and wide random reads can exhaust the renderer.
  if (!indexed && mode === 'slice' && sliceAxis !== 2 && info.indexedStaging && info.remote) {
    const reader = await serverOrthogonalReader(info.key, info.remote)
    indexed = { bytes: await reader.plane!(sliceAxis, sliceIndex, frameIndex, nativeSteps), size: 0 }
    remotePlane = true
  }
  if (indexed) self.postMessage({ indexed: { cacheKey: info.key, size: indexed.size } })
  ensureCurrent()
  if (indexed) {
    if (indexed.bytes.byteLength !== (remotePlane ? count : targetShape[0] * targetShape[1]) * bytesPerVoxel) throw new Error('切片像素长度不匹配')
    if (native && (remotePlane || strides.every(value => value === 1))) pixels = new Constructor(indexed.bytes)
    else {
      pixels = new Constructor(count)
      const view = new DataView(indexed.bytes), width = remotePlane ? dimensions[0] : targetShape[0]
      for (let y = 0; y < dimensions[1]; y++) for (let x = 0; x < dimensions[0]; x++) {
        const value = readValue(view, (remotePlane ? x + width * y : x * strides[0] + width * y * strides[1]) * bytesPerVoxel, header) * slope + intercept
        pixels[x + dimensions[0] * y] = Number.isFinite(value) ? value : 0
      }
    }
  } else if (native && strides.every(value => value === 1) && (mode === 'volume' || sliceAxis === 2)) {
    pixels = new Constructor(count)
    const blockPixels = Math.floor(READ_CHUNK_BYTES / bytesPerVoxel)
    for (let base = 0; base < count; base += blockPixels) {
      ensureCurrent()
      const length = Math.min(blockPixels, count - base)
      pixels.set(new Constructor(await file.slice(selectionStart + base * bytesPerVoxel, selectionStart + (base + length) * bytesPerVoxel).arrayBuffer()), base)
    }
    ensureCurrent()
  } else if (mode === 'slice' && sliceAxis === 2) {
    // Scaled PET and float64 planes are contiguous too. The general sampler used
    // to allocate several IJK arrays per pixel even for a complete axial plane.
    pixels = new Constructor(count)
    const rowBytes = originalDimensions[0] * bytesPerVoxel
    const rowsPerBlock = Math.max(1, Math.floor(READ_CHUNK_BYTES / (rowBytes * strides[1])))
    for (let firstRow = 0; firstRow < dimensions[1]; firstRow += rowsPerBlock) {
      ensureCurrent()
      const rows = Math.min(rowsPerBlock, dimensions[1] - firstRow)
      const start = selectionStart + firstRow * strides[1] * rowBytes
      const end = Math.min(selectionEnd, start + ((rows - 1) * strides[1] + 1) * rowBytes)
      const block = new DataView(await file.slice(start, end).arrayBuffer())
      ensureCurrent()
      const raw = header.littleEndian ? new rawPixelTypes[header.datatypeCode](block.buffer) : undefined
      for (let row = 0; row < rows; row++) {
        let offset = row * strides[1] * rowBytes
        let output = (firstRow + row) * dimensions[0]
        for (let x = 0; x < dimensions[0]; x++, offset += strides[0] * bytesPerVoxel) {
          // intensityRange below sanitizes non-finite values in place once.
          pixels[output++] = (raw ? raw[offset / bytesPerVoxel] : readValue(block, offset, header)) * slope + intercept
        }
      }
    }
  } else if (mode === 'slice' && sliceAxis === 1) {
    pixels = new Constructor(count)
    // Coronal planes need one contiguous source row per z, rather than reading all skipped rows.
    const rowBytes = originalDimensions[0] * bytesPerVoxel
    for (let base = 0; base < dimensions[1]; base += 32) {
      ensureCurrent()
      const rows = await completeBatch(Array.from({ length: Math.min(32, dimensions[1] - base) }, (_, row) => {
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
  } else if (mode === 'slice' && sliceAxis === 0 && originalDimensions[0] * originalDimensions[1] * bytesPerVoxel <= READ_CHUNK_BYTES) {
    pixels = new Constructor(count)
    const slabBytes = originalDimensions[0] * originalDimensions[1] * bytesPerVoxel
    const batch = Math.max(1, Math.floor(READ_CHUNK_BYTES / slabBytes))
    // Parallel, bounded 8 MiB slabs amortize file I/O without allocating an entire large frame.
    for (let base = 0; base < dimensions[1]; base += batch) {
      ensureCurrent()
      const slabs = await completeBatch(Array.from({ length: Math.min(batch, dimensions[1] - base) }, (_, slab) => {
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
    while (outputIndex < count) {
      ensureCurrent()
      const start = rawOffset()
      const end = Math.min(selectionEnd, start + READ_CHUNK_BYTES)
      const block = new DataView(await file.slice(start, end).arrayBuffer())
      ensureCurrent()
      while (outputIndex < count && rawOffset() + bytesPerVoxel <= end) {
        const value = readValue(block, rawOffset() - start, header) * slope + intercept
        pixels[outputIndex++] = Number.isFinite(value) ? value : 0
        if (++ox === dimensions[0]) { ox = 0; if (++oy === dimensions[1]) { oy = 0; oz++ } }
      }
    }
  }
  }
  const displayOrigin = [...origin] as Vec3
  if (mode === 'slice') for (let axis = 0; axis < 3; axis++) displayOrigin[axis] += direction[sliceAxis * 3 + axis] * spacing[sliceAxis] * sliceIndex
  const preview = strides.some(value => value > 1) ? {
    originalDimensions: [...originalDimensions] as Vec3, displayDimensions: [...dimensions] as Vec3, strides: [...strides] as Vec3,
    reason: mode === 'slice' ? '低带宽只读预览，原始清晰度正在加载' : '三维表面采样预览；切片显示保留原始像素',
  } : undefined
  return { dimensions, originalDimensions, spacing: planeSpacing.map((value, axis) => value * strides[axis]) as Vec3, origin: displayOrigin, direction: planeDirection,
    pixels, mode, frameIndex, sliceIndex: mode === 'slice' ? sliceIndex : undefined, sliceAxis: mode === 'slice' ? sliceAxis : undefined, preview, volumeCount, spatialVerified: (info.header.qform_code > 0 || info.header.sform_code > 0) && [1,2,3].includes(info.header.xyzt_units & 7) }
}

async function decode(request: VolumeRequest, options: ReadingLoadOptions) {
    const info = await inspectFile(request.image)
    ensureCurrent()
    const hasPatientLabels = request.masks.some(mask => !mask.id && ['wg', 'pz', 'tz'].includes(mask.zone))
    const result = await decodeSelection(info, options, undefined, request.masks.length + (hasPatientLabels ? 1 : 0))
    const range = intensityRange(result.pixels)
    let labels: Uint8Array | undefined
    const maskLayers: { id: string; pixels: Uint8Array }[] = []
    if (request.masks.length) {
      if (hasPatientLabels) labels = new Uint8Array(result.pixels.length)
      const ordered = [...request.masks].sort((a, b) => ['wg', 'pz', 'tz'].indexOf(a.zone) - ['wg', 'pz', 'tz'].indexOf(b.zone))
      const decodedMasks: { descriptor: typeof ordered[number]; pixels: Uint8Array }[] = []
      const decodeMask = async (descriptor: typeof ordered[number]) => {
        ensureCurrent()
        const zone = descriptor.zone
        const maskInfo = await inspectFile(descriptor)
        ensureCurrent()
        if(!result.spatialVerified||!(maskInfo.header.qform_code>0||maskInfo.header.sform_code>0)||![1,2,3].includes(maskInfo.header.xyzt_units&7))throw new Error('影像或掩膜缺少明确的空间坐标或单位，无法验证叠加位置')
        if (maskInfo.volumeCount !== 1 || maskInfo.dimensions.some((v, i) => v !== info.dimensions[i]) ||
          maskInfo.spacing.some((v, i) => Math.abs(v - info.spacing[i]) > 0.001) || maskInfo.origin.some((v, i) => Math.abs(v - info.origin[i]) > 0.01) ||
          maskInfo.direction.some((v, i) => Math.abs(v - info.direction[i]) > 0.001)) throw new Error(`${zone.toUpperCase()} 掩膜与影像空间坐标不一致，已停止叠加`)
        const mask = maskInfo === info && result.frameIndex === 0 ? result : await decodeSelection(maskInfo, { ...options, mode: result.mode, sliceIndex: result.sliceIndex, frameIndex: 0, nativeSliceIfPreview: false }, result.preview?.strides ?? [1, 1, 1])
        const pixels = new Uint8Array(result.pixels.length)
        const patientZone = !descriptor.id && ['wg', 'pz', 'tz'].includes(zone)
        // Overlays are binary, so they need no display-window percentile pass.
        for (let index = 0; index < pixels.length; index++) {
          const value = mask.pixels[index]
          if ((patientZone ? value > 0 : value !== 0) && Number.isFinite(value)) pixels[index] = 1
        }
        return { descriptor, pixels }
      }
      // Bound temporary float64 decode buffers; retain only compact binary masks.
      for (let offset = 0; offset < ordered.length; offset += 2) {
        decodedMasks.push(...await completeBatch(ordered.slice(offset, offset + 2).map(decodeMask)))
      }
      for (const { descriptor, pixels } of decodedMasks) {
        const zone = descriptor.zone, label = zone === 'wg' ? 1 : zone === 'pz' ? 2 : 3
        if (labels && !descriptor.id && ['wg', 'pz', 'tz'].includes(zone)) {
          for (let index = 0; index < pixels.length; index++) if (pixels[index]) labels[index] = label
        }
        maskLayers.push({ id: descriptor.id || zone, pixels })
      }
    }
    return { ...result, ...range, labels, maskLayers: maskLayers.length ? maskLayers : undefined }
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
    networkController = new AbortController()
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
      else self.postMessage({ id: job.id, error: error instanceof Error ? error.message : '影像解码失败', indexedUnavailable: error instanceof IndexedNiftiUnavailable })
    } finally { cancelledRequests.delete(job.id) }
  }
  currentRequest = -1; running = false
  self.postMessage({ idle: true })
}
self.onmessage = ({ data }: MessageEvent<Partial<Job> & { cancel?: number }>) => {
  if (data.cancel !== undefined) { cancelledRequests.add(data.cancel); if (data.cancel === currentRequest) networkController?.abort(); return }
  if (!data.request || !data.options) return
  queue.push({ id: data.id ?? 0, request: data.request, options: data.options })
  void drain()
}
