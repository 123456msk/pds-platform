import type { ReadingSource } from '../../api/reading'
import type { ReadingVolume, Vec3 } from './types'
import { externalGeometry, type ExternalGeometry } from './externalMasks'

export type NativeAxis = 0 | 1 | 2
export type AnatomicalAxes = [NativeAxis, NativeAxis, NativeAxis]

/** One-to-one native axes for sagittal, coronal and axial planes. Never reorder pixels. */
export function anatomicalAxes(direction: readonly number[]): AnatomicalAxes {
  const permutations: AnatomicalAxes[] = [[0,1,2],[0,2,1],[1,0,2],[1,2,0],[2,0,1],[2,1,0]]
  return permutations.reduce((best, candidate) => {
    const score = (axes: AnatomicalAxes) => axes.reduce<number>((sum, native, physical) => sum + Math.abs(direction[native * 3 + physical] ?? 0), 0)
    return score(candidate) > score(best) ? candidate : best
  })
}

/** Slicer's radiological slice offsets increase toward S, A and L respectively. */
export function slicePhysicalPosition(data: ReadingVolume) {
  const normal = data.direction.slice(6, 9)
  const anatomical = normal.map(Math.abs).indexOf(Math.max(...normal.map(Math.abs)))
  // LPS axes are L/P/S. The coronal slider instead increases toward anterior.
  const preferredSign = anatomical === 1 ? -1 : 1
  const reversed = normal[anatomical] * preferredSign < 0
  const length = Math.hypot(...normal) || 1
  const forward = normal.map(value => value * (reversed ? -1 : 1) / length)
  return {
    positionLabel: (['L', 'A', 'S'] as const)[anatomical]!,
    positionMm: data.origin.reduce((sum, value, axis) => sum + value * forward[axis], 0),
    spacing: data.spacing[2] / (data.preview?.strides[2] || 1),
    reversed,
  }
}

/** UI navigation only. Requests, crosshairs and analysis selections remain native IJK. */
export function reverseSliceOrder(data: ReadingVolume): boolean {
  return slicePhysicalPosition(data).reversed
}
export function nativeToDisplay(index: number, count: number, reversed: boolean) { return reversed ? count - 1 - index : index }
export const displayToNative = nativeToDisplay

/** Sample only the visible buffer; never decode or request data on mouse movement. */
export function sliceProbeSample(data: ReadingVolume, sliceAxis: NativeAxis, local: [number, number]) {
  const pixel = local.map(Math.round)
  const inside = pixel.every((value, axis) => value >= 0 && value < data.dimensions[axis])
  const axes = [0, 1, 2].filter(axis => axis !== sliceAxis), strides = data.preview?.strides ?? [1, 1, 1]
  const ijk: Vec3 = [0, 0, 0]
  ijk[sliceAxis] = data.sliceIndex ?? 0
  ijk[axes[0]] = pixel[0] * strides[0]; ijk[axes[1]] = pixel[1] * strides[1]
  const worldLps = [0, 1, 2].map(world => data.origin[world] + pixel.reduce((sum, value, axis) =>
    sum + value * data.spacing[axis] * data.direction[axis * 3 + world], 0)) as Vec3
  const value = inside ? data.pixels[pixel[0] + data.dimensions[0] * pixel[1]] : undefined
  return { ijk, worldLps, inside, value: value !== undefined && Number.isFinite(value) ? value : null }
}

export async function sourceGeometry(source: ReadingSource): Promise<ExternalGeometry> {
  const metadata = source.image.geometry, affine = metadata?.affine_lps
  if (affine?.length === 4 || affine?.length === 3) {
    const spacing = [0,1,2].map(axis => Math.hypot(...[0,1,2].map(row => affine[row][axis]))) as Vec3
    if (spacing.every(value => Number.isFinite(value) && value > 0)) {
      return { dimensions: source.image.shape.slice(0,3) as Vec3, spacing,
        origin: [affine[0][3],affine[1][3],affine[2][3]],
        direction: [0,1,2].flatMap(axis => [0,1,2].map(row => affine[row][axis] / spacing[axis])) as ReadingVolume['direction'] }
    }
  }
  return externalGeometry(source)
}

export function voxelToWorld(point: Vec3, geometry: ExternalGeometry): Vec3 {
  return [0,1,2].map(row => geometry.origin[row] + point.reduce((sum, value, axis) => sum + value * geometry.spacing[axis] * geometry.direction[axis * 3 + row], 0)) as Vec3
}
export function worldToVoxel(world: Vec3, geometry: ExternalGeometry): Vec3 {
  const delta = world.map((value, axis) => value - geometry.origin[axis])
  const m=[0,1,2].map(row=>[0,1,2].map(axis=>geometry.direction[axis*3+row]*geometry.spacing[axis]))
  const [a,b,c]=m[0],[d,e,f]=m[1],[g,h,i]=m[2]
  const det=a*(e*i-f*h)-b*(d*i-f*g)+c*(d*h-e*g)
  if(!Number.isFinite(det)||Math.abs(det)<1e-12)throw new Error('影像空间矩阵不可逆')
  const inverse=[[e*i-f*h,c*h-b*i,b*f-c*e],[f*g-d*i,a*i-c*g,c*d-a*f],[d*h-e*g,b*g-a*h,a*e-b*d]]
  return inverse.map(row=>row.reduce((sum,value,index)=>sum+value*delta[index],0)/det) as Vec3
}
/** Compose provider registration with native image geometry; never change the stored image grid. */
export function referenceGeometry(geometry:ExternalGeometry,source:ReadingSource):ExternalGeometry{
  const matrix=source.image.geometry?.to_reference_lps
  if(!matrix)return geometry
  if(matrix.length!==4||matrix.some(row=>row.length!==4||row.some(value=>!Number.isFinite(value))))throw new Error('配准变换无效')
  const origin=[0,1,2].map(row=>matrix[row][3]+geometry.origin.reduce((sum,value,axis)=>sum+matrix[row][axis]*value,0)) as Vec3
  const spacing:Vec3=[0,0,0],direction:number[]=[]
  for(let axis=0;axis<3;axis++){
    const column=[0,1,2].map(row=>[0,1,2].reduce((sum,k)=>sum+matrix[row][k]*geometry.direction[axis*3+k]*geometry.spacing[axis],0))
    spacing[axis]=Math.hypot(...column)
    if(spacing[axis]<1e-8)throw new Error('配准变换不可逆')
    direction.push(...column.map(value=>value/spacing[axis]))
  }
  return {...geometry,origin,spacing,direction:direction as ReadingVolume['direction']}
}
export function canLinkSources(first: ReadingSource | null, second: ReadingSource | null): boolean {
  if (!first || !second) return false
  if (first.image === second.image || first.id === second.id) return true
  const a = first.image.geometry, b = second.image.geometry
  return !!(a?.spatial_verified && b?.spatial_verified && a.reference_id && a.reference_id === b.reference_id)
}
