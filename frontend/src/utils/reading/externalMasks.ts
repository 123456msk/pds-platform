import * as nifti from 'nifti-reader-js'
import type { ReadingKind, ReadingSource, VoxelChange } from '../../api/reading'
import { randomId } from '../randomId'
import type { ReadingVolume, Vec3 } from './types'
import { dicomGeometry, readDicomHeader, readPrefix } from './externalHeaders'
import { voxelAffine } from './niftiGeometry'
import { maskWorkingSource } from './maskFiles'
import { sourceMaskChanges } from './maskDrafts'
import { readingSourceTransport } from './sourceTransport'

export type MaskZone = string
export interface ExternalImportRow {
  id: string
  source: ReadingSource
  selected: boolean
  role: 'image' | 'mask'
  targetId: string
  zone: MaskZone
  kind: ReadingKind
}
export interface ExternalGeometry { dimensions: Vec3; spacing: Vec3; origin: Vec3; direction: ReadingVolume['direction']; verified?: boolean }
const savedEdits = new Map<string, Map<number, number>>()
const savedMaskEdits = new Map<string, Map<string, Map<number, number>>>()
const maskPalette = ['#49a0ff', '#f4b139', '#30c299', '#d98bc8', '#a78bfa', '#f97360', '#38cddd', '#a6cb52']
const geometryCache = new WeakMap<object, Promise<ExternalGeometry>>()
const stem = (name: string) => name.split(/[\\/]/).pop()!.replace(/\.nii(?:\.gz)?$/i, '').toLowerCase()
const parentName = (name: string) => stem(name).replace(/(?:[_\-. ]?(?:pz|tz|wg|whole))?[_\-. ]?(?:mask|seg|label).*$/i, '').replace(/[_\-. ]+$/g, '')
const isLocal = (source: ReadingSource) => !!(source.image.file || source.image.dicomFiles?.length)

export function buildExternalImportPlan(incoming: ReadingSource[], existing: ReadingSource[] = []): ExternalImportRow[] {
  const rows = incoming.map(source => {
    const name = stem(source.image.name)
    const mask = !!source.image.file && /(?:mask|segmentation|(?:^|[_\-. ])seg(?:$|[_\-. ])|(?:^|[_\-. ])label(?:$|[_\-. ]))/i.test(name)
    const zone: MaskZone = /(?:^|[_\-. ])pz|pz[_\-. ]?mask/i.test(name) ? 'pz' : /(?:^|[_\-. ])tz|tz[_\-. ]?mask/i.test(name) ? 'tz' : 'wg'
    const kind = source.kind === 'other' && /^(?:mri|mr)(?:$|[_\-. ])/.test(name) ? 't2w' : source.kind
    return { id: source.id, source, selected: true, role: mask ? 'mask' as const : 'image' as const, targetId: '', zone, kind }
  })
  const images = [...existing, ...rows.filter(row => row.role === 'image').map(row => row.source)]
  for (const row of rows) if (row.role === 'mask') {
    const name = parentName(row.source.image.name)
    const compatible = images.filter(source => source.image.shape.slice(0, 3).every((size, axis) => size === row.source.image.shape[axis]))
    const named = compatible.filter(source => stem(source.image.name) === name || parentName(source.image.name) === name)
    row.targetId = (named.length === 1 ? named[0] : compatible.length === 1 ? compatible[0] : undefined)?.id || ''
  }
  return rows
}

export async function externalGeometry(source: ReadingSource): Promise<ExternalGeometry> {
  const identity = source.image.file || source.image.dicomFiles || source.image
  if (!source.image.file && !source.image.dicomFiles && !source.image.url) throw new Error('缺少影像文件')
  let pending = geometryCache.get(identity)
  if (!pending) {
    pending = (async () => {
      if (!source.image.file && !source.image.dicomFiles) {
        const { createReadingSession } = await import('./loadVolume')
        const session = createReadingSession({ image: source.image, masks: [] })
        try {
          const data = await session.load({ mode: 'slice', sliceIndex: 0, frameIndex: 0, maxPixelBytes: 16 * 1024 * 1024 }, new AbortController().signal)
          return { dimensions: data.originalDimensions, spacing: data.spacing.map((value, axis) => value / (data.preview?.strides[axis] || 1)) as Vec3, origin: data.origin, direction: data.direction, verified: source.image.geometry?.spatial_verified ?? data.spatialVerified ?? false }
        } finally { session.dispose() }
      }
      if (source.image.dicomFiles) {
        const headers = []
        for (const file of source.image.dicomFiles) headers.push(await readDicomHeader(file))
        const value = dicomGeometry(headers)
        return { dimensions: value.dimensions, spacing: value.spacing, origin: value.origin, direction: value.direction, verified: value.spatial }
      }
      const file = source.image.file!
      const bytes = await readPrefix(file, 552, /\.gz$/i.test(file.name))
      if (bytes.length < 352 || !nifti.isNIFTI(bytes.buffer)) throw new Error(`${file.name} 不是有效的 NIfTI`)
      const view = new DataView(bytes.buffer)
      const headerSize = view.getInt32(0, true) === 348 || view.getInt32(0, false) === 348 ? 348 : 540
      bytes[headerSize] = 0
      const header = nifti.readHeader(bytes.buffer)
      const dimensions = header.dims.slice(1, 4).map(value => Math.max(1, value)) as Vec3
      const affine = voxelAffine(header, bytes.buffer, dimensions)
      const unit = (header.xyzt_units & 7) === 1 ? 1000 : (header.xyzt_units & 7) === 3 ? .001 : 1
      const origin: Vec3 = [-affine[0][3] * unit, -affine[1][3] * unit, affine[2][3] * unit]
      const spacing = [0, 0, 0] as Vec3, direction: number[] = []
      for (let axis = 0; axis < 3; axis++) {
        const column = [-affine[0][axis] * unit, -affine[1][axis] * unit, affine[2][axis] * unit]
        spacing[axis] = Math.hypot(...column)
        if (!Number.isFinite(spacing[axis]) || spacing[axis] <= 0) throw new Error(`${file.name} 空间坐标无效`)
        direction.push(...column.map(value => value / spacing[axis]))
      }
      return { dimensions, spacing, origin, direction: direction as ReadingVolume['direction'], verified: (header.qform_code > 0 || header.sform_code > 0) && [1,2,3].includes(header.xyzt_units & 7) }
    })()
    geometryCache.set(identity, pending)
  }
  return pending
}

/** Confirm the association before it can appear in a viewport; pixel loading checks it again. */
export async function applyExternalImportPlan(rows: ExternalImportRow[], existing: ReadingSource[] = []): Promise<ReadingSource[]> {
  const sources = [...existing]
  const imageIds = new Set(sources.map(source => source.id))
  const mutable = new Set<string>()
  for (const row of rows) if (row.selected && row.role === 'image') {
    if (imageIds.has(row.id)) throw new Error('同一影像不能重复导入')
    sources.push({ ...row.source, kind: row.kind, masks: [...row.source.masks] }); imageIds.add(row.id); mutable.add(row.id)
  }
  for (const row of rows) if (row.selected && row.role === 'mask') {
    const targetIndex = sources.findIndex(source => source.id === row.targetId)
    let target = sources[targetIndex]
    if (!target) throw new Error(`请为 ${row.source.image.name} 选择所属影像`)
    if (!mutable.has(target.id)) { target = { ...target, masks: [...target.masks] }; sources[targetIndex] = target; mutable.add(target.id) }
    if (!row.source.image.file || row.source.image.volume_count !== 1) throw new Error(`${row.source.image.name}：掩膜须为单体积 NIfTI`)
    if (target.masks.some(mask => mask.file === row.source.image.file)) throw new Error(`${target.label} 已关联此掩膜文件`)
    const [image, mask] = await Promise.all([externalGeometry(target), externalGeometry(row.source)])
    if(!image.verified||!mask.verified)throw new Error(`${row.source.image.name} 或所属影像缺少明确的空间坐标或单位，无法确认掩膜对齐`)
    if (mask.dimensions.some((value, axis) => value !== image.dimensions[axis]) ||
      mask.spacing.some((value, axis) => Math.abs(value - image.spacing[axis]) > .001) ||
      mask.origin.some((value, axis) => Math.abs(value - image.origin[axis]) > .01) ||
      mask.direction.some((value, axis) => Math.abs(value - image.direction[axis]) > .001)) {
      throw new Error(`${row.source.image.name} 与 ${target.label} 的尺寸或空间坐标不一致，不能直接叠加`)
    }
    const id = `mask-${randomId()}`
    target.masks.push({ ...row.source.image, id, zone: id, label: row.source.label, color: maskPalette[target.masks.length % maskPalette.length] })
    target.editable = true
  }
  return sources
}

export function saveExternalEdits(source: ReadingSource, changes: VoxelChange[]) {
  if (!isLocal(source)) throw new Error('外部掩膜保存只接受本地影像')
  const count = source.image.shape.slice(0, 3).reduce((product, size) => product * size, 1)
  const edits = new Map(savedEdits.get(source.id))
  for (const change of changes) {
    if (!Number.isInteger(change.index) || change.index < 0 || change.index >= count || ![0, 1, 2, 3].includes(change.label)) throw new Error('掩膜修改坐标或标签无效')
    edits.set(change.index, change.label)
  }
  savedEdits.set(source.id, edits)
}
export function getExternalEdits(source: ReadingSource): VoxelChange[] {
  return [...(savedEdits.get(source.id) || [])].map(([index, label]) => ({ index, label }))
}
export function clearExternalEdits(source?: ReadingSource) {
  if (source) { savedEdits.delete(source.id); savedMaskEdits.delete(source.id) }
  else { savedEdits.clear(); savedMaskEdits.clear() }
}

export function saveExternalMaskEdits(source: ReadingSource, maskId: string, changes: VoxelChange[]) {
  if (!isLocal(source)) throw new Error('外部掩膜保存只接受本地影像')
  if (!changes.length) return
  if (!source.masks.some(mask => (mask.id || mask.zone) === maskId)) throw new Error('所选掩膜不存在')
  const count = source.image.shape.slice(0, 3).reduce((product, size) => product * size, 1)
  const masks = savedMaskEdits.get(source.id) || new Map<string, Map<number, number>>()
  const edits = new Map(masks.get(maskId))
  for (const change of changes) {
    if (!Number.isInteger(change.index) || change.index < 0 || change.index >= count || ![0, 1].includes(change.label)) throw new Error('掩膜修改坐标或像素值无效')
    edits.set(change.index, change.label)
  }
  masks.set(maskId, edits); savedMaskEdits.set(source.id, masks)
}
export function getExternalMaskEdits(source: ReadingSource, maskId: string): VoxelChange[] {
  return [...(savedMaskEdits.get(source.id)?.get(maskId) || [])].map(([index, label]) => ({ index, label }))
}
export function snapshotExternalMaskEdits(source: ReadingSource, ids: string[]) {
  return { legacy: new Map(savedEdits.get(source.id)), masks: new Map(ids.map(id => [id, new Map(savedMaskEdits.get(source.id)?.get(id))])) }
}
export function restoreExternalMaskEdits(source: ReadingSource, snapshot: ReturnType<typeof snapshotExternalMaskEdits>) {
  savedEdits.set(source.id, new Map(snapshot.legacy))
  const masks = savedMaskEdits.get(source.id) || new Map<string, Map<number,number>>()
  for (const [id, values] of snapshot.masks) masks.set(id, new Map(values))
  savedMaskEdits.set(source.id, masks)
}
export function clearBakedExternalEdits(source: ReadingSource, ids: string[], legacy = false) {
  if (legacy) savedEdits.delete(source.id)
  for (const id of ids) savedMaskEdits.get(source.id)?.delete(id)
}
export function applyExternalMaskEdits(source: ReadingSource, data: ReadingVolume) {
  const masks = savedMaskEdits.get(source.id)
  const layers = (data as ReadingVolume & { maskLayers?: { id: string; pixels: Uint8Array }[] }).maskLayers
  if (!masks?.size || !layers?.length) return
  const [nx, ny] = data.originalDimensions, axis = (data as ReadingVolume & { sliceAxis?: number }).sliceAxis ?? 2
  const axes = [0, 1, 2].filter(value => value !== axis), stride = data.preview?.strides || [1, 1, 1]
  for (const layer of layers) for (const [index, label] of masks.get(layer.id) || []) {
    const coordinates = [index % nx, Math.floor(index / nx) % ny, Math.floor(index / (nx * ny))]
    let local: number
    if (data.mode === 'slice') {
      if (coordinates[axis] !== data.sliceIndex || coordinates[axes[0]] % stride[0] || coordinates[axes[1]] % stride[1]) continue
      local = coordinates[axes[0]] / stride[0] + data.dimensions[0] * (coordinates[axes[1]] / stride[1])
    } else {
      if (coordinates.some((value, dimension) => value % stride[dimension])) continue
      local = coordinates[0] / stride[0] + data.dimensions[0] * (coordinates[1] / stride[1] + data.dimensions[1] * coordinates[2] / stride[2])
    }
    if (local >= 0 && local < layer.pixels.length) layer.pixels[local] = label
  }
}

/** Apply saved edits to decoded baseline pixels without allocating the complete mask volume. */
export function applyExternalEdits(source: ReadingSource, data: ReadingVolume) {
  applyExternalMaskEdits(source, data)
  const edits = savedEdits.get(source.id)
  if (!edits?.size || !isLocal(source)) return
  const [nx, ny] = data.originalDimensions, plane = nx * ny
  const stride = data.preview?.strides || [1, 1, 1]
  for (const [index, label] of edits) {
    const x = index % nx, y = Math.floor(index / nx) % ny, z = Math.floor(index / plane)
    if (data.mode === 'slice' && z !== data.sliceIndex) continue
    if (x % stride[0] || y % stride[1] || data.mode === 'volume' && z % stride[2]) continue
    const local = x / stride[0] + data.dimensions[0] * (y / stride[1] + data.dimensions[1] * (data.mode === 'slice' ? 0 : z / stride[2]))
    if (!data.labels) data.labels = new Uint8Array(data.pixels.length)
    data.labels[local] = label
  }
}

export async function exportExternalMasks(source: ReadingSource, changes: VoxelChange[] = []): Promise<{ blob: Blob; name: string }> {
  source = maskWorkingSource(source)
  if (!source.masks.length) throw new Error('请选择包含掩膜的影像')
  const combined = new Map(getExternalEdits(source).map(change => [change.index, change.label]))
  for (const change of changes) combined.set(change.index, change.label)
  const geometry = await externalGeometry(source)
  return new Promise((resolve, reject) => {
    const worker = new Worker(new URL('./maskExport.worker.ts', import.meta.url), { type: 'module' })
    const stop = () => { clearTimeout(timeout); worker.terminate() }
    const timeout = window.setTimeout(() => { stop(); reject(new Error('掩膜导出超时，请重试')) }, 600000)
    worker.onmessage = ({ data }: MessageEvent<{ blob?: Blob; error?: string }>) => {
      stop()
      if (data.error || !data.blob) {
        if (data.error === 'SESSION_EXPIRED') window.dispatchEvent(new CustomEvent('pds:session-expired', { detail: 'expired' }))
        reject(new Error(data.error === 'SESSION_EXPIRED' ? '登录已过期，请重新登录' : data.error || '掩膜导出失败'))
      }
      else resolve({ blob: data.blob, name: `${stem(source.image.name).replace(/[\\/:*?"<>|]/g, '_')}_masks.zip` })
    }
    worker.onerror = event => { stop(); reject(new Error(event.message || '掩膜导出器启动失败')) }
    // File objects are structured-cloneable; Vue proxies and reactive metadata arrays are not.
    const transport = readingSourceTransport(source), drafts=sourceMaskChanges(source.id)
    const maskChanges = Object.fromEntries(source.masks.map(mask=>{const id=mask.id||mask.zone,values=new Map(savedMaskEdits.get(source.id)?.get(id));for(const change of drafts[id]||[])values.set(change.index,change.label);return[id,[...values].map(([index,label])=>({index,label}))]}))
    try { worker.postMessage({ source: transport, geometry, local: isLocal(source)||source.masks.every(mask=>!!mask.id), maskChanges, changes: [...combined].map(([index, label]) => ({ index, label })) }) }
    catch (error) { stop(); reject(error) }
  })
}
