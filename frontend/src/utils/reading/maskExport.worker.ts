import * as nifti from 'nifti-reader-js'
import { Zip, ZipDeflate } from 'fflate'
import type { ReadingSource, VoxelChange } from '../../api/reading'
import type { ExternalGeometry } from './externalMasks'
import { prepareNiftiFile, releaseNiftiFile } from './niftiCache'

type MaskInfo = { file: File; header: nifti.NIFTI1 | nifti.NIFTI2; bytesPerVoxel: number; zone: string; id: string; name: string }
function niftiHeader(geometry: ExternalGeometry) {
  if (geometry.dimensions.some(size => !Number.isInteger(size) || size < 1 || size > 32767)) throw new Error('掩膜尺寸超出 NIfTI-1 导出范围')
  const bytes = new Uint8Array(352), view = new DataView(bytes.buffer)
  view.setInt32(0, 348, true); view.setInt16(40, 3, true)
  for (let axis = 0; axis < 3; axis++) { view.setInt16(42 + axis * 2, geometry.dimensions[axis], true); view.setFloat32(80 + axis * 4, geometry.spacing[axis], true) }
  view.setInt16(48, 1, true); view.setInt16(70, 2, true); view.setInt16(72, 8, true)
  view.setFloat32(76, 1, true); view.setFloat32(108, 352, true); view.setFloat32(112, 1, true)
  bytes[123] = 2 // mm
  view.setInt16(254, 1, true) // Exact LPS-to-RAS sform, including oblique/permuted axes.
  for (let row = 0; row < 3; row++) {
    const sign = row < 2 ? -1 : 1
    for (let column = 0; column < 3; column++) view.setFloat32(280 + row * 16 + column * 4, geometry.direction[column * 3 + row] * geometry.spacing[column] * sign, true)
    view.setFloat32(292 + row * 16, geometry.origin[row] * sign, true)
  }
  bytes.set(new TextEncoder().encode('PDS edited binary mask'), 148)
  bytes.set([110, 43, 49, 0], 344)
  return bytes
}
function valueAt(view: DataView, offset: number, header: MaskInfo['header']) {
  switch (header.datatypeCode) {
    case 2: return view.getUint8(offset)
    case 4: return view.getInt16(offset, header.littleEndian)
    case 8: return view.getInt32(offset, header.littleEndian)
    case 16: return view.getFloat32(offset, header.littleEndian)
    case 64: return view.getFloat64(offset, header.littleEndian)
    case 256: return view.getInt8(offset)
    case 512: return view.getUint16(offset, header.littleEndian)
    case 768: return view.getUint32(offset, header.littleEndian)
    default: throw new Error('不支持此掩膜数据类型')
  }
}
async function fillMaskSlice(info: MaskInfo, z: number, labels: Uint8Array, independent = false) {
  const { file, header, bytesPerVoxel } = info
  const start = header.vox_offset + z * labels.length * bytesPerVoxel
  const slope = Number.isFinite(header.scl_slope) && header.scl_slope !== 0 ? header.scl_slope : 1
  const intercept = header.scl_slope && Number.isFinite(header.scl_inter) ? header.scl_inter : 0
  const label = info.zone === 'wg' ? 1 : info.zone === 'pz' ? 2 : 3
  const blockPixels = Math.floor(4 * 1024 * 1024 / bytesPerVoxel)
  for (let begin = 0; begin < labels.length; begin += blockPixels) {
    const count = Math.min(blockPixels, labels.length - begin)
    const view = new DataView(await file.slice(start + begin * bytesPerVoxel, start + (begin + count) * bytesPerVoxel).arrayBuffer())
    if (view.byteLength !== count * bytesPerVoxel) throw new Error('掩膜像素数据不完整')
    for (let i = 0; i < count; i++) {
      const value = valueAt(view, i * bytesPerVoxel, header) * slope + intercept
      if (independent ? value !== 0 : value > 0) labels[begin + i] = label
    }
  }
}

self.onmessage = async ({ data }: MessageEvent<{ source: ReadingSource; geometry: ExternalGeometry; changes: VoxelChange[]; local: boolean; maskChanges: Record<string, VoxelChange[]> }>) => {
  const keys: string[] = []
  let response: { blob?: Blob; error?: string }
  try {
    const { source, geometry, changes } = data, infos: MaskInfo[] = []
    const voxelCount = geometry.dimensions.reduce((product, size) => product * size, 1)
    for (const mask of source.masks) {
      if (!mask?.file && !mask?.url) continue
      const key = `mask-export-${crypto.randomUUID()}`; keys.push(key)
      const file = await prepareNiftiFile({ file: mask.file, url: mask.url }, key)
      const bytes = new Uint8Array(await file.slice(0, 544).arrayBuffer())
      if (!nifti.isNIFTI(bytes.buffer)) throw new Error(`${mask.name} 不是有效的 NIfTI`)
      const view = new DataView(bytes.buffer)
      bytes[view.getInt32(0, true) === 348 || view.getInt32(0, false) === 348 ? 348 : 540] = 0
      const header = nifti.readHeader(bytes.buffer), bytesPerVoxel = header.numBitsPerVoxel / 8
      if (![2, 4, 8, 16, 64, 256, 512, 768].includes(header.datatypeCode) || file.size < header.vox_offset + voxelCount * bytesPerVoxel) throw new Error(`${mask.name} 像素类型不支持或数据不完整`)
      infos.push({ file, header, bytesPerVoxel, zone: mask.zone, id: mask.id || mask.zone, name: mask.name })
    }
    const patches = new Map<number, VoxelChange[]>(), sliceSize = geometry.dimensions[0] * geometry.dimensions[1]
    for (const change of changes) {
      if (!Number.isInteger(change.index) || change.index < 0 || change.index >= voxelCount || ![0, 1, 2, 3].includes(change.label)) throw new Error('掩膜修改坐标或标签无效')
      const z = Math.floor(change.index / sliceSize), list = patches.get(z) || []
      list.push(change); patches.set(z, list)
    }
    const chunks: Uint8Array<ArrayBuffer>[] = []
    let outputBytes = 0
    const archive = new Zip((error, chunk) => {
      if (error) throw error
      outputBytes += chunk.byteLength
      if (outputBytes > 512 * 1024 * 1024) throw new Error('掩膜导出包超过浏览器内存预算，请分批处理')
      chunks.push(new Uint8Array(chunk))
    })
    const prefix = source.image.name.split(/[\\/]/).pop()!.replace(/\.nii(?:\.gz)?$/i, '').replace(/[\\/:*?"<>|]/g, '_')
    const usedNames = new Set<string>()
    const plans = data.local ? infos.map(info => ({ zone: info.zone, info })) : source.masks.map(mask => ({ zone: mask.zone, info: undefined as MaskInfo | undefined }))
    // External masks are independent files: overlap is preserved and only that file's edits apply.
    for (const { zone, info } of plans) {
      const baseName = info ? info.name.split(/[\\/]/).pop()!.replace(/\.nii(?:\.gz)?$/i, '').replace(/[\\/:*?"<>|]/g, '_') : `${prefix}_${zone}_mask`
      let name = `${baseName}.nii`, suffix = 2
      while (usedNames.has(name)) name = `${baseName} (${suffix++}).nii`
      usedNames.add(name)
      const ownPatches = new Map<number, VoxelChange[]>()
      if (info) for (const change of data.maskChanges[info.id] || []) {
        if (!Number.isInteger(change.index) || change.index < 0 || change.index >= voxelCount || ![0, 1].includes(change.label)) throw new Error('掩膜修改坐标或像素值无效')
        const z = Math.floor(change.index / sliceSize), list = ownPatches.get(z) || []
        list.push(change); ownPatches.set(z, list)
      }
      const entry = new ZipDeflate(name, { level: 3 }); archive.add(entry)
      entry.push(niftiHeader(geometry))
      for (let z = 0; z < geometry.dimensions[2]; z++) {
        const labels = new Uint8Array(sliceSize)
        if (info) await fillMaskSlice(info, z, labels, true)
        else for (const item of infos) await fillMaskSlice(item, z, labels)
        const binary = new Uint8Array(sliceSize), label = zone === 'pz' ? 2 : 3
        if (!info) for (const change of patches.get(z) || []) labels[change.index % sliceSize] = change.label
        for (let index = 0; index < binary.length; index++) binary[index] = info || zone === 'wg' ? Number(labels[index] > 0) : Number(labels[index] === label)
        if (info) for (const change of ownPatches.get(z) || []) binary[change.index % sliceSize] = change.label
        entry.push(binary, z === geometry.dimensions[2] - 1)
      }
    }
    archive.end()
    response = { blob: new Blob(chunks, { type: 'application/zip' }) }
  } catch (error) { response = { error: error instanceof Error ? error.message : '掩膜导出失败' } }
  finally { await Promise.all(keys.map(key => releaseNiftiFile(key).catch(() => {}))) }
  self.postMessage(response)
}
