import { parseDicom, type DataSet } from 'dicom-parser'
import * as nifti from 'nifti-reader-js'
import type { ReadingKind, ReadingGeometry, ReadingSliceProvenance } from '../../api/reading'
import type { Vec3 } from './types'
import { voxelAffine } from './niftiGeometry'

export interface DicomFrameInfo {
  position: number[]
  orientation: number[]
  spacing: number[]
  frame: number
  temporal: string
  bValue?: number
}
export interface DicomHeader {
  uid: string
  study: string
  frameOfReferenceUID?: string
  description: string
  kind: ReadingKind
  width: number
  height: number
  bits: number
  instance: number
  instanceNumber: string | null
  thickness: number
  syntax: string
  photometric: string
  frames: DicomFrameInfo[]
}
export interface DicomSlice extends DicomFrameInfo { fileIndex: number; distance: number }
const numbers = (value?: string) => (value || '').split('\\').filter(Boolean).map(Number)
const valid = (value: number[], length: number) => value.length === length && value.every(Number.isFinite)
const item = (ds: DataSet | undefined, tag: string) => ds?.elements[tag]?.items?.[0]?.dataSet
const first = (...values: (string | undefined)[]) => values.find(Boolean)
const scalar = (ds: DataSet | undefined, tag: string) => {
  if (!ds?.elements[tag]) return undefined
  const vr = ds.elements[tag]!.vr
  const implicitBValue = !vr && tag === 'x00189087' && ds.elements[tag]!.length === 8
  const value = vr === 'FD' || implicitBValue ? ds.double(tag) : vr === 'FL' ? ds.float(tag) : vr === 'UL' ? ds.uint32(tag) : vr === 'US' ? ds.uint16(tag) : ds.string(tag)
  return value === undefined ? undefined : String(value)
}
export function inferKind(text: string): ReadingKind {
  const name = text.toLowerCase()
  if (/adc|apparent.diffusion/.test(name)) return 'adc'
  if (/dwi|diffusion|resolve_diff|(?:^|[_\W])diff(?:$|[_\W])/.test(name)) return 'dwi'
  if (/(?:^|[_\W])t2|tse|fse/.test(name)) return 't2w'
  if (/(?:^|[_\W])(?:pet|pt)(?:$|[_\W])/.test(name)) return 'pet'
  if (/(?:^|[_\W])ct(?:$|[_\W])/.test(name)) return 'ct'
  return 'other'
}
export async function readPrefix(blob: Blob, limit: number, gzip = false): Promise<Uint8Array<ArrayBuffer>> {
  if (!gzip) return new Uint8Array(await blob.slice(0, limit).arrayBuffer())
  const reader = blob.stream().pipeThrough(new DecompressionStream('gzip')).getReader()
  const result = new Uint8Array(limit)
  let length = 0
  try {
    while (length < limit) {
      const chunk = await reader.read()
      if (chunk.done) break
      const part = chunk.value.subarray(0, limit - length)
      result.set(part, length); length += part.length
    }
  } finally { await reader.cancel().catch(() => {}); reader.releaseLock() }
  return result.slice(0, length)
}
export async function readNiftiHeader(file: File) {
  const bytes = await readPrefix(file, 552, /\.gz$/i.test(file.name))
  if (bytes.length < 352 || !nifti.isNIFTI(bytes.buffer)) throw new Error('不是有效的 NIfTI 影像')
  const view = new DataView(bytes.buffer)
  const headerSize = view.getInt32(0, true) === 348 || view.getInt32(0, false) === 348 ? 348 : 540
  if (bytes.length < headerSize + 4) throw new Error('NIfTI 文件头不完整')
  // Only the fixed header is needed; a large extension must not trigger a read past this prefix.
  bytes[headerSize] = 0
  const header = nifti.readHeader(bytes.buffer)
  if (!header) throw new Error('不是有效的 NIfTI 影像')
  const dimensions = header.dims[0]
  if (dimensions < 2 || dimensions > 4) throw new Error('当前阅片支持 2D / 3D / 4D NIfTI')
  const shape = header.dims.slice(1, dimensions + 1)
  if (shape.length === 2) shape.push(1)
  const affine = voxelAffine(header, bytes.buffer, shape.slice(0, 3) as Vec3)
  const unit = (header.xyzt_units & 7) === 1 ? 1000 : (header.xyzt_units & 7) === 3 ? .001 : 1
  const spacing = [0, 1, 2].map(axis => Math.hypot(...affine.map(row => row[axis]!)) * unit)
  if (shape.some(n => !Number.isSafeInteger(n) || n < 1) || spacing.some(n => !Number.isFinite(n) || n <= 0)) throw new Error('NIfTI 尺寸或空间间距无效')
  const decoded = shape.reduce((total, n) => total * n, 1) * header.numBitsPerVoxel / 8
  if (!Number.isSafeInteger(decoded) || decoded < 1) throw new Error('NIfTI 体积过大或数据类型无效')
  return { shape, spacing, volume_count: shape[3] || 1, byte_size: file.size, decoded_byte_size: decoded }
}

function parseHeader(bytes: Uint8Array): DicomHeader | undefined {
  let ds: DataSet | undefined
  try {
    const part10 = bytes.length >= 132 && String.fromCharCode(...bytes.subarray(128, 132)) === 'DICM'
    ds = parseDicom(bytes, { untilTag: 'x7fe00010', ...(part10 ? {} : { TransferSyntaxUID: '1.2.840.10008.1.2' }) })
  } catch (error) { ds = (error as { dataSet?: DataSet }).dataSet }
  // Do not accept an incomplete enhanced header before its functional groups
  // have been parsed: that could silently assign later frames fallback geometry.
  if (!ds || !(ds.elements.x7fe00010 || ds.elements.x7fe00008 || ds.elements.x7fe00009)) return
  const uid = ds.string('x0020000e'), width = ds.uint16('x00280011') || 0, height = ds.uint16('x00280010') || 0
  if (!uid || !width || !height) return
  const frameCount = Number(ds.string('x00280008') || 1)
  if (!Number.isSafeInteger(frameCount) || frameCount < 1 || frameCount > 100000) throw new Error('DICOM 帧数无效或超过本地读取上限')
  const samples = ds.uint16('x00280002') || 1
  if (samples !== 1) throw new Error('当前三维阅片支持灰度 DICOM，暂不支持彩色图像')
  const photometric = ds.string('x00280004') || ''
  if (photometric && photometric !== 'MONOCHROME2') throw new Error(`当前阅片暂不支持 ${photometric} 的显示映射，请先转换为 MONOCHROME2`)
  const shared = item(ds, 'x52009229'), perFrame = ds.elements.x52009230?.items
  if (perFrame && perFrame.length < frameCount) return
  const get = (frame: DataSet | undefined, sequence: string, tag: string) => first(item(frame, sequence)?.string(tag), item(shared, sequence)?.string(tag), ds!.string(tag))
  const thickness = Number(first(item(shared, 'x00289110')?.string('x00180088'), ds.string('x00180088'), ds.string('x00180050')) || 1)
  const frames = Array.from({ length: frameCount }, (_, frame) => {
    const per = perFrame?.[frame]?.dataSet
    const position = numbers(get(per, 'x00209113', 'x00200032'))
    const orientation = numbers(get(per, 'x00209116', 'x00200037'))
    const spacing = numbers(get(per, 'x00289110', 'x00280030'))
    const rawBValue = first(scalar(item(per, 'x00189117'), 'x00189087'), scalar(item(shared, 'x00189117'), 'x00189087'), scalar(ds, 'x00189087'))
    const bValue = Number(rawBValue)
    const temporal = [first(scalar(item(per, 'x00209111'), 'x00209128'), ds!.string('x00200100')) || '', rawBValue || ''].join(':')
    if (frameCount > 1 && !perFrame) throw new Error('多帧 DICOM 缺少逐帧空间位置，暂不能可靠重建三维体积')
    return { position, orientation, spacing, frame, temporal, bValue: Number.isFinite(bValue) && bValue >= 0 ? bValue : undefined }
  })
  const charset = ds.string('x00080005') || ''
  const raw = ds.elements.x0008103e
  const description = raw ? new TextDecoder(charset.includes('192') ? 'utf-8' : /GB18030|GBK|ISO_IR 58/.test(charset) ? 'gb18030' : 'windows-1252')
    .decode(ds.byteArray.subarray(raw.dataOffset, raw.dataOffset + raw.length)).replace(/[\0 ]+$/, '') : ''
  const modality = ds.string('x00080060') || ''
  return { uid, study: ds.string('x0020000d') || '', frameOfReferenceUID: ds.string('x00200052') || '', description, width, height,
    kind: modality === 'CT' ? 'ct' : ['PT', 'PET'].includes(modality) ? 'pet' : inferKind([description, ds.string('x00181030'), ds.string('x00080008')].join(' ')),
    bits: ds.uint16('x00280100') || 16, instance: Number(ds.string('x00200013') || 0), instanceNumber: ds.string('x00200013')?.trim() || null, thickness: Math.abs(thickness),
    syntax: ds.string('x00020010') || '1.2.840.10008.1.2', photometric, frames }
}
export async function readDicomHeader(file: File): Promise<DicomHeader> {
  for (const limit of [65536, 262144, ...[2, 4, 8, 16, 32].map(value => value * 1024 * 1024)]) {
    const header = parseHeader(await readPrefix(file, limit))
    if (header) return header
    if (file.size <= limit) break
  }
  throw new Error('未识别为可阅片 DICOM，或头信息超过 32 MiB')
}
export function dicomGeometry(headers: DicomHeader[]) {
  const reference = headers[0]
  if (!reference) throw new Error('没有 DICOM 图像')
  if(new Set(headers.map(header=>header.frameOfReferenceUID||'')).size>1)throw new Error('DICOM 序列包含不同的空间参考，请拆分查看')
  const firstFrame = reference.frames[0]!
  const spatial = valid(firstFrame.orientation, 6) && valid(firstFrame.position, 3) && valid(firstFrame.spacing, 2)
  if(spatial&&firstFrame.spacing.some(value=>value<=0))throw new Error('DICOM 像素间距必须为正数')
  if (!spatial && (headers.length > 1 || reference.frames.length > 1)) throw new Error('DICOM 序列缺少空间坐标，不能可靠重建体积')
  const row = spatial ? firstFrame.orientation.slice(0, 3) : [1, 0, 0]
  const column = spatial ? firstFrame.orientation.slice(3) : [0, 1, 0]
  const normal = [row[1]! * column[2]! - row[2]! * column[1]!, row[2]! * column[0]! - row[0]! * column[2]!, row[0]! * column[1]! - row[1]! * column[0]!]
  const norm = Math.hypot(...normal)
  if (norm < .99 || norm > 1.01 || Math.abs(Math.hypot(...row)-1)>.001 || Math.abs(Math.hypot(...column)-1)>.001 || Math.abs(row.reduce((n, v, i) => n + v * column[i]!, 0)) > .001) throw new Error('DICOM 方向矩阵无效')
  const groups = new Map<string, DicomSlice[][]>()
  headers.forEach((header, fileIndex) => {
    if (header.width !== reference.width || header.height !== reference.height) throw new Error('同一 DICOM 序列包含不同矩阵尺寸')
    header.frames.forEach(frame => {
      if (spatial && (!valid(frame.position, 3) || !valid(frame.orientation, 6) || frame.orientation.some((v, i) => Math.abs(v - firstFrame.orientation[i]!) > .001)
        || !valid(frame.spacing, 2) || frame.spacing.some((v, i) => Math.abs(v - firstFrame.spacing[i]!) > .001))) throw new Error('序列空间方向或像素间距不一致，请拆分序列')
      const position = spatial ? frame.position : [0, 0, 0]
      const distance = normal.reduce((n, v, i) => n + v * position[i]!, 0)
      const buckets = groups.get(frame.temporal) || []
      let bucket = buckets.find(values => !values.some(value => Math.abs(value.distance - distance) < .001))
      if (!bucket) { bucket = []; buckets.push(bucket) }
      bucket.push({ ...frame, position, distance, fileIndex }); groups.set(frame.temporal, buckets)
    })
  })
  const volumes = [...groups.values()].flat().map(volume => volume.sort((a, b) => a.distance - b.distance))
  const base = volumes[0]!
  let z = reference.thickness || 1
  if (base.length > 1) {
    z = (base[base.length - 1]!.distance - base[0]!.distance) / (base.length - 1)
    if (z <= 0 || base.some((slice, index) => Math.abs(slice.distance - base[0]!.distance - index * z) > Math.max(.05, z * .02))) throw new Error('切片间距不均匀或缺片，暂不能可靠重建三维体积')
  }
  if (volumes.some(volume => volume.length !== base.length || volume.some((slice, index) => Math.abs(slice.distance - base[index]!.distance) > .05))) throw new Error('多时相 / 多 b 值序列的切片位置不完整，请先拆分')
  if (spatial && volumes.some(volume => volume.some(slice => slice.position.some((value, axis) =>
    Math.abs(value - base[0]!.position[axis]! - normal[axis]! * (slice.distance - base[0]!.distance)) > .05)))) {
    throw new Error('切片空间位置存在平面内偏移，暂不能可靠重建规则三维体积')
  }
  const dimensions: Vec3 = [reference.width, reference.height, base.length]
  const spacing: Vec3 = spatial ? [firstFrame.spacing[1]!, firstFrame.spacing[0]!, z] : [1, 1, z]
  const origin = base[0]!.position as Vec3
  return { volumes, dimensions, spacing, origin, direction: [...row, ...column, ...normal] as [number,number,number,number,number,number,number,number,number], spatial }
}

/** Follow the same spatially sorted slices as pixel decoding, retaining original DICOM identifiers. */
export function dicomSliceProvenance(headers: DicomHeader[], geometry: ReturnType<typeof dicomGeometry>): ReadingSliceProvenance {
  return { axis: 2, volumes: geometry.volumes.map(volume => {
    const frame_numbers = volume.map(slice => headers[slice.fileIndex]!.frames.length > 1 ? slice.frame + 1 : null)
    return {
      instance_numbers: volume.map(slice => headers[slice.fileIndex]!.instanceNumber),
      // This is the actual 1-based frame within its source file, not an InstanceNumber substitute.
      ...(frame_numbers.some(frame => frame !== null) ? { frame_numbers } : {}),
    }
  }) }
}

export function dicomDiffusionValues(geometry: ReturnType<typeof dicomGeometry>) {
  const values = geometry.volumes.map(volume => {
    const value = volume[0]?.bValue
    return value === undefined || volume.some(slice => slice.bValue !== value) ? null : value
  })
  return values.some(value => value !== null) ? values : undefined
}

export async function dicomReadingGeometry(headers: DicomHeader[], geometry: ReturnType<typeof dicomGeometry>): Promise<ReadingGeometry> {
  const {dimensions,spacing,origin,direction,spatial}=geometry
  const affine_lps=[0,1,2].map(row=>[...([0,1,2].map(column=>direction[column*3+row]*spacing[column])),origin[row]])
  affine_lps.push([0,0,0,1])
  const grid = JSON.stringify([dimensions, affine_lps])
  const gridId = typeof crypto.subtle?.digest === 'function'
    ? Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(grid))), byte => byte.toString(16).padStart(2, '0')).join('')
    : grid
  const uid=headers[0]?.frameOfReferenceUID||'',same=!!uid&&headers.every(header=>header.frameOfReferenceUID===uid)
  return{grid_id:gridId,affine_lps,shape:[...dimensions],spacing_mm:[...spacing],origin_lps:[...origin],direction_lps:[...direction],spatial_verified:spatial,reference_id:spatial&&same?`dicom:${uid}`:undefined,frame_of_reference_uid:same?uid:undefined}
}
