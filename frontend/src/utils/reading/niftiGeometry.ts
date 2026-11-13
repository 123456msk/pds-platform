import type * as nifti from 'nifti-reader-js'
import type { Vec3 } from './types'
/** Match nibabel's affine choice used by the backend, including NIfTI-2 qform-only files. */
export function voxelAffine(header: nifti.NIFTI1 | nifti.NIFTI2, buffer: ArrayBuffer, dimensions: Vec3) {
  if (header.sform_code > 0) {
    const view = new DataView(buffer)
    const isNifti2 = view.getInt32(0, header.littleEndian) === 540
    return [0, 1, 2].map(row => [0, 1, 2, 3].map(column => isNifti2
      ? view.getFloat64(400 + (row * 4 + column) * 8, header.littleEndian)
      : view.getFloat32(280 + (row * 4 + column) * 4, header.littleEndian)))
  }
  if (header.qform_code > 0) {
    let b = header.quatern_b, c = header.quatern_c, d = header.quatern_d
    const squared = b * b + c * c + d * d
    let a = Math.sqrt(Math.max(0, 1 - squared))
    if (squared > 1) { const length = Math.sqrt(squared); b /= length; c /= length; d /= length; a = 0 }
    const matrix = [
      [a * a + b * b - c * c - d * d, 2 * (b * c - a * d), 2 * (b * d + a * c)],
      [2 * (b * c + a * d), a * a + c * c - b * b - d * d, 2 * (c * d - a * b)],
      [2 * (b * d - a * c), 2 * (c * d + a * b), a * a + d * d - b * b - c * c],
    ]
    const scale = [header.pixDims[1], header.pixDims[2], header.pixDims[3] * (header.pixDims[0] < 0 ? -1 : 1)]
    const offset = [header.qoffset_x, header.qoffset_y, header.qoffset_z]
    return matrix.map((row, i) => [...row.map((value, j) => value * scale[j]), offset[i]])
  }
  const scale = [-header.pixDims[1], header.pixDims[2], header.pixDims[3]]
  return [0, 1, 2].map(row => [...[0, 1, 2].map(column => row === column ? scale[row] : 0), -scale[row] * (dimensions[row] - 1) / 2])
}


