import type { ReadingGeometry } from '../../api/reading'
import type { ReadingVolume } from './types'
import { anatomicalAxes } from './anatomicalAxes'

export interface HeadToFootAxis {
  axis: 0 | 1 | 2
  reverse: boolean
  count: number
  firstCenterZ: number
  lastCenterZ: number
  stepZ: number
}
type Geometry = Pick<ReadingGeometry, 'shape' | 'affine_lps'> & Partial<ReadingGeometry>

/** Slice ordinals descend along patient Z; this never changes pixels or S/A/L navigation. */
export function headToFootAxis(geometry?: Geometry): HeadToFootAxis | undefined {
  if (!geometry || geometry.spatial_verified === false) return undefined
  const shape = geometry.shape, affine = geometry.affine_lps
  if (shape?.length !== 3 || shape.some(n => !Number.isInteger(n) || n < 1)
    || affine?.length !== 4 || affine.some(row => row.length !== 4 || row.some(n => !Number.isFinite(n)))) return undefined
  const recorded = geometry.head_to_foot
  let axis = recorded?.axis ?? geometry.anatomical_axes?.axial.axis
  if (axis === undefined) {
    const spacing = [0, 1, 2].map(column => Math.hypot(affine[0]![column]!, affine[1]![column]!, affine[2]![column]!))
    if (spacing.some(value => value < 1e-8)) return undefined
    const direction = [0, 1, 2].flatMap(column => [0, 1, 2].map(row => affine[row]![column]! / spacing[column]!))
    axis = anatomicalAxes(direction)[2]
  }
  if (![0, 1, 2].includes(axis)) return undefined
  const count = shape[axis]!, nativeStep = affine[2]![axis]!
  if (Math.abs(nativeStep) < 1e-8) return undefined
  const reverse = nativeStep > 0
  const nativeFirstZ = affine[2]![3]! + [0, 1, 2].filter(column => column !== axis)
    .reduce((sum, column) => sum + affine[2]![column]! * (shape[column]! - 1) / 2, 0)
  const firstCenterZ = nativeFirstZ + (reverse ? count - 1 : 0) * nativeStep
  const lastCenterZ = nativeFirstZ + (reverse ? 0 : count - 1) * nativeStep
  const stepZ = -Math.abs(nativeStep)
  if (recorded && (recorded.count !== count || recorded.reverse !== reverse || recorded.index_base !== 1
    || recorded.coordinate !== 'patient_z_mm' || recorded.order !== 'descending' || recorded.reference !== 'slice_center'
    || ![recorded.first_center_z_mm, recorded.last_center_z_mm, recorded.step_z_mm].every(Number.isFinite)
    || Math.abs(recorded.first_center_z_mm - firstCenterZ) > .001
    || Math.abs(recorded.last_center_z_mm - lastCenterZ) > .001 || Math.abs(recorded.step_z_mm - stepZ) > .001)) return undefined
  return { axis, reverse, count, firstCenterZ, lastCenterZ, stepZ }
}

export function headToFootSlice(nativeIndex: number, order?: HeadToFootAxis) {
  if (!order || !Number.isInteger(nativeIndex) || nativeIndex < 0 || nativeIndex >= order.count) return null
  return { index: order.reverse ? order.count - nativeIndex : nativeIndex + 1, count: order.count }
}

/** Reconstruct the original header lattice from the visible slice only, including preview strides. */
export function sliceHeadToFootAxis(data: ReadingVolume, sliceAxis: 0 | 1 | 2): HeadToFootAxis | undefined {
  const nativeAxes = [...[0, 1, 2].filter(axis => axis !== sliceAxis), sliceAxis]
  const strides = data.preview?.strides ?? [1, 1, 1]
  const affine = [[0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 0], [0, 0, 0, 1]]
  for (let local = 0; local < 3; local++) for (let world = 0; world < 3; world++)
    affine[world]![nativeAxes[local]!] = data.direction[local * 3 + world]! * data.spacing[local]! / strides[local]!
  for (let world = 0; world < 3; world++)
    affine[world]![3] = data.origin[world]! - affine[world]![sliceAxis]! * (data.sliceIndex ?? 0)
  return headToFootAxis({ shape: data.originalDimensions, affine_lps: affine })
}
