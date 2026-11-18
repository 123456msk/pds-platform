import type { ExternalGeometry } from './externalMasks'

export function niftiHeader(geometry: ExternalGeometry) {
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

/** Reuse a small zero block so a large empty mask does not allocate its full volume in JS. */
export function createEmptyMaskFile(geometry: ExternalGeometry, name: string): File {
  if (!geometry.verified) throw new Error('影像缺少明确的空间坐标，无法新建对齐的 Mask')
  const header = niftiHeader(geometry)
  const bytes = geometry.dimensions.reduce((product, size) => product * size, 1)
  const block = new Uint8Array(Math.min(bytes, 1024 * 1024))
  const parts: BlobPart[] = [header]
  for (let offset = 0; offset < bytes; offset += block.length) parts.push(offset + block.length <= bytes ? block : block.slice(0, bytes - offset))
  return new File(parts, `${name.replace(/[\\/:*?"<>|]/g, '_')}.nii`, { type: 'application/octet-stream' })
}
