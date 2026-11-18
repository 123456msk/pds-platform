interface SliceFrame { slice: number }

interface SliceRequest<Frame extends SliceFrame> {
  frame?: Frame | null
  slice?: number | null
  failed?: boolean
}

export function psmaSliceLabel(slices: readonly number[], slice?: number | null) {
  const position = slice == null ? -1 : slices.indexOf(slice)
  return position < 0 ? undefined : `第 ${position + 1} / ${slices.length} 层`
}

export function resolvePsmaFrames<Mri extends SliceFrame, Pet extends SliceFrame>(
  mri: SliceRequest<Mri>, pet: SliceRequest<Pet>, linked: boolean,
) {
  const currentMri = mri.frame?.slice === mri.slice ? mri.frame : undefined
  const currentPet = pet.frame?.slice === pet.slice ? pet.frame : undefined
  const waiting = linked && ((!currentMri && !mri.failed) || (!currentPet && !pet.failed))
  return { mri: waiting ? undefined : currentMri, pet: waiting ? undefined : currentPet, waiting }
}
import { anatomicalAxes } from './anatomicalAxes'


export function validAffine(affine?: number[][] | null): affine is number[][] {
  if (!affine || affine.length !== 4 || !affine.every(row => row.length === 4 && row.every(Number.isFinite))
    || !affine[3].every((value, axis) => Math.abs(value - (axis === 3 ? 1 : 0)) < 1e-6)) return false
  const [[a, b, c], [d, e, f], [g, h, i]] = affine
  return Math.abs(a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)) > 1e-12
}

export function psmaLpsPosition(affine: number[][] | null | undefined, point: readonly number[]) {
  if (!validAffine(affine) || point.length !== 3 || !point.every(Number.isFinite)) return undefined
  return affine.slice(0, 3).map(row => row.slice(0, 3).reduce((value, component, axis) => value + component * point[axis], row[3]))
}

export function psmaPlaneOrientation(affine?: number[][] | null) {
  if (!validAffine(affine)) return undefined
  const direction = [0, 1, 2].flatMap(axis => [0, 1, 2].map(row => affine[row][axis]))
  try {
    const axes = anatomicalAxes(direction)
    const positive = ['L', 'P', 'S'], negative = ['R', 'A', 'I']
    const edges = (native: 0 | 1) => {
      const patient = axes.indexOf(native)
      return affine[patient][native] > 0 ? [negative[patient], positive[patient]] : [positive[patient], negative[patient]]
    }
    const [left, right] = edges(0), [top, bottom] = edges(1)
    return { left, right, top, bottom, plane: ['矢状位', '冠状位', '轴位'][axes.indexOf(2)] }
  } catch { return undefined }
}
