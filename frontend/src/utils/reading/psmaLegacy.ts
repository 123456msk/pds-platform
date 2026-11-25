import type { HotspotResult } from '../../api/hotspots'
import { loadPsmaRegionFrame, type PsmaPetFrame, type PsmaRegionFrame, type PsmaRegionMetadata } from '../../api/psmaRegion'
import { readingApi, type ReadingSource } from '../../api/reading'
import { createReadingSession, createStagedReadingSession, type ReadingSession } from './loadVolume'
import { supportsPsmaStaging } from './psmaLocal'
import { validAffine } from './psmaPresentation'
import { sourceGeometry, voxelToWorld, worldToVoxel } from './spatialNavigation'
import type { Vec3 } from './types'

export type LegacyPsmaSource = Pick<HotspotResult, 'source_job_id' | 'mri_size' | 'mri_to_pet_lps' | 'source_hashes'>
type Geometry = Awaited<ReturnType<typeof sourceGeometry>>
type Grid = { geometry: Geometry; affine: number[][] }

function sameShape(left: readonly number[], right: readonly number[]) {
  return left.length === right.length && left.every((size, axis) => size === right[axis])
}

async function verifiedGrid(source?: ReadingSource): Promise<Grid | undefined> {
  const metadata = source?.image.geometry, affine = metadata?.affine_lps
  if (!source || !metadata?.spatial_verified || !validAffine(affine)) return undefined
  return { geometry: await sourceGeometry(source), affine }
}

export function exactPsmaGridOffset(saved: Geometry, original: Geometry): Vec3 | undefined {
  const origin: Vec3 = [0, 0, 0]
  const relative = worldToVoxel(voxelToWorld(origin, saved), original)
  const offset = relative.map(Math.round) as Vec3
  const inside = relative.every((value, axis) => Math.abs(value - offset[axis]) <= 1e-4
    && offset[axis] >= 0 && offset[axis] + saved.dimensions[axis] <= original.dimensions[axis])
  if (!inside) return undefined
  for (const axis of [0, 1, 2] as const) {
    const basis: Vec3 = [0, 0, 0]
    basis[axis] = 1
    const projected = worldToVoxel(voxelToWorld(basis, saved), original)
    if (projected.some((value, index) => Math.abs(value - relative[index] - basis[index]) > 1e-5)) return undefined
  }
  return offset
}

function linkedMatrix(mri: Geometry, pet: Geometry, transform: number[][]) {
  const map = (point: Vec3) => {
    const world = voxelToWorld(point, mri)
    return worldToVoxel(transform.slice(0, 3).map(row => row.slice(0, 3).reduce((value, component, index) =>
      value + component * world[index], row[3])) as Vec3, pet)
  }
  const origin = map([0, 0, 0])
  const basis = [map([1, 0, 0]), map([0, 1, 0]), map([0, 0, 1])]
  const matrix = origin.map((value, row) => [...basis.map(column => column[row] - value), value])
  return [...matrix, [0, 0, 0, 1]]
}

function frameCount(source: ReadingSource) {
  const shape = source.image.shape
  return (shape.length === 3 || (shape.length === 4 && shape[3] === 1)) && shape.slice(0, 3).every(size => Number.isInteger(size) && size > 0)
    ? shape[2] : 0
}

async function nativePlane(session: ReadingSession, source: ReadingSource, slice: number, signal: AbortSignal) {
  const frame = await session.load({ mode: 'slice', sliceAxis: 2, sliceIndex: slice, frameIndex: 0,
    maxPixelBytes: 24 * 1024 * 1024, maxTextureDimension: 4096 }, signal)
  if (frame.preview || frame.sliceIndex !== slice || !sameShape(frame.dimensions.slice(0, 2), source.image.shape.slice(0, 2))) {
    throw new Error('未能读取完整原始切片')
  }
  return frame.pixels instanceof Float64Array ? frame.pixels : Float64Array.from(frame.pixels)
}

export function expandLegacyPsmaOverlay(mri: Float64Array, width: number, height: number, slice: number,
  local?: { frame: PsmaRegionFrame; width: number; height: number; left: number; top: number }): PsmaRegionFrame {
  const count = width * height
  const pet = new Float64Array(count), mask = new Uint8Array(count), support = new Uint8Array(count)
  if (local) for (let row = 0; row < local.height; row++) {
    const start = row * local.width, stop = start + local.width, destination = (local.top + row) * width + local.left
    pet.set(local.frame.pet.subarray(start, stop), destination)
    mask.set(local.frame.mask.subarray(start, stop), destination)
    support.set(local.frame.support.subarray(start, stop), destination)
  }
  return { slice, mri, pet, mask, support }
}

export interface LegacyPsmaReader {
  metadata: PsmaRegionMetadata
  mri?: (slice: number, signal: AbortSignal) => Promise<PsmaRegionFrame>
  pet?: (slice: number, signal: AbortSignal) => Promise<PsmaPetFrame>
  dispose(): void
}

/** Recover originals from the exact alignment job associated with this saved heatmap. */
export async function prepareLegacyPsmaReader(examinationId: number, old: PsmaRegionMetadata, result: LegacyPsmaSource,
  signal: AbortSignal): Promise<LegacyPsmaReader> {
  const jobId = result.source_job_id
  const sessions = new Set<ReadingSession>()
  const dispose = () => {
    for (const session of sessions) session.dispose({ finishStaging: false })
    sessions.clear()
  }
  const canStage = await supportsPsmaStaging()
  async function originalSession(source: ReadingSource, firstIndex: number) {
    const request = { image: source.image, masks: [] }
    if (canStage) {
      const session = createStagedReadingSession(request)
      sessions.add(session)
      try {
        return { session, first: await nativePlane(session, source, firstIndex, signal) }
      } catch {
        session.dispose({ finishStaging: false })
        sessions.delete(session)
        signal.throwIfAborted()
      }
    }
    const session = createReadingSession(request)
    sessions.add(session)
    return { session }
  }
  const reader: LegacyPsmaReader = { metadata: old, dispose }
  if (!jobId) return reader
  try {
    signal.throwIfAborted()
    const alignment = await readingApi.catalog(examinationId, jobId, undefined, ['t2w', 'pet'])
    if (signal.aborted) return reader
    const sources = alignment.sources.filter(source => source.job_id === jobId && source.stage === 'alignment')
    const sourceIds = [...new Set(sources.map(source => source.series_id).filter(Boolean))]
    if (!sourceIds.length) return reader
    const originals = (await readingApi.catalog(examinationId, undefined, sourceIds, ['t2w', 'pet'])).sources
    if (signal.aborted) return reader
    const savedMri = sources.find(source => source.kind === 't2w')
    const savedPet = sources.find(source => source.kind === 'pet')
    const original = (source?: ReadingSource) => source && originals.find(item => item.stage === 'original'
      && item.kind === source.kind && item.series_id === source.series_id && frameCount(item) > 0)
    const originalMri = original(savedMri), originalPet = original(savedPet)
    const [savedMriGrid, originalMriGrid, savedPetGrid, originalPetGrid] = await Promise.all(
      [savedMri, originalMri, savedPet, originalPet].map(verifiedGrid))
    if (signal.aborted) return reader
    const hashes = new Set(Object.values(result.source_hashes ?? {}))
    const matchingHash = (source?: ReadingSource) => !hashes.size || !source?.image.content_id || hashes.has(source.image.content_id)
    const savedShape = result.mri_size ?? savedMri?.image.shape.slice(0, 3)
    const [left, top] = old.crop_origin
    const cropVerified = savedShape && savedMriGrid && sameShape(savedShape, savedMriGrid.geometry.dimensions)
      && Number.isInteger(left) && Number.isInteger(top) && left >= 0 && top >= 0
      && left + old.width <= savedShape[0] && top + old.height <= savedShape[1]
      && old.slices.every(slice => Number.isInteger(slice) && slice >= 0 && slice < savedShape[2])
    const offset = cropVerified && originalMriGrid && matchingHash(savedMri)
      ? exactPsmaGridOffset(savedMriGrid.geometry, originalMriGrid.geometry) : undefined
    let displayedMri: Geometry | undefined
    if (savedMriGrid && cropVerified && matchingHash(savedMri)) {
      displayedMri = { ...savedMriGrid.geometry, origin: voxelToWorld([left, top, 0], savedMriGrid.geometry) }
      reader.metadata = { ...old, mri_affine_lps: savedMriGrid.affine.map((row, axis) => axis < 3
        ? [...row.slice(0, 3), displayedMri!.origin[axis]] : row) }
    }
    if (offset && originalMri && originalMriGrid) {
      const [width, height, depth] = originalMriGrid.geometry.dimensions
      const firstSlice = old.default_slice + offset[2]
      const { session, first } = await originalSession(originalMri, firstSlice)
      const firstMri = first ?? await nativePlane(session, originalMri, firstSlice, signal).catch(() => undefined)
      if (signal.aborted) return reader
      if (firstMri) {
        displayedMri = originalMriGrid.geometry
        reader.metadata = { ...reader.metadata, width, height, spacing: [displayedMri.spacing[0], displayedMri.spacing[1]],
          slices: Array.from({ length: depth }, (_, index) => index), default_slice: firstSlice,
          crop_origin: [0, 0], mri_overlay_offset: offset, mri_full_fov: true, mri_affine_lps: originalMriGrid.affine,
          mri_content_revision: originalMri.image.content_id || originalMri.image.url }
        reader.mri = async (slice, requestSignal) => {
          const savedSlice = slice - offset[2]
          const [mri, local] = await Promise.all([
            slice === firstSlice ? firstMri : nativePlane(session, originalMri, slice, requestSignal),
            old.slices.includes(savedSlice) ? loadPsmaRegionFrame(examinationId, old, savedSlice, requestSignal) : undefined,
          ])
          return expandLegacyPsmaOverlay(mri, width, height, slice,
            local ? { frame: local, width: old.width, height: old.height, left: offset[0] + left, top: offset[1] + top } : undefined)
        }
      }
    }
    if (originalPet) {
      const [width, height, depth] = originalPet.image.shape
      const defaultSlice = Math.floor(depth / 2)
      const { session, first } = await originalSession(originalPet, defaultSlice)
      signal.throwIfAborted()
      const transform = result.mri_to_pet_lps
      const link = displayedMri && originalPetGrid && savedPetGrid && matchingHash(savedPet) && validAffine(transform)
        && exactPsmaGridOffset(savedPetGrid.geometry, originalPetGrid.geometry)
        ? linkedMatrix(displayedMri, originalPetGrid.geometry, transform) : null
      reader.metadata = { ...reader.metadata, pet_full_fov: true,
        native_pet: { width, height, spacing: [originalPet.image.spacing[0], originalPet.image.spacing[1]],
          slices: Array.from({ length: depth }, (_, index) => index), default_slice: defaultSlice,
          range: old.pet_full_range, inferred_range: true, affine_lps: originalPetGrid?.affine, mri_to_pet_index: link,
          content_revision: originalPet.image.content_id || originalPet.image.url } }
      reader.pet = async (slice, requestSignal) => ({
        slice, pixels: slice === defaultSlice && first ? first : await nativePlane(session, originalPet, slice, requestSignal),
      })
    }
  } catch {
    // A legacy local result remains readable when the catalogue/original streams are unavailable.
  }
  return reader
}
