import type { PsmaPetFrame, PsmaRegionFrame, PsmaRegionMetadata } from '../../api/psmaRegion'
import { createStagedReadingSession } from './loadVolume'
import type { ReadingPixels } from './types'

/** Place a verified same-axes crop onto its original grid, preserving native voxel indices. */
function embed<T extends Uint8Array | Float64Array>(out: T, width: number, values: ArrayLike<number>, shape: number[], offset: number[]) {
  for (let y = 0; y < shape[1]; y++) {
    const start = (y + offset[1]) * width + offset[0]
    for (let x = 0; x < shape[0]; x++) out[start + x] = values[y * shape[0] + x]
  }
  return out
}

export async function stagePsmaVolumes(eid: number, meta: PsmaRegionMetadata, signal: AbortSignal, progress: (bytes: number) => void) {
  const loaded = new Map<string, number>()
  const sources = Object.fromEntries(Object.entries(meta.local_volumes!).map(([role, content_id]) => {
    const url = `/api/examinations/${eid}/hotspots/regional/volumes/${role}?revision=${encodeURIComponent(meta.revision)}`
    return [role, createStagedReadingSession({ image: { url, content_id }, masks: [] }, { cacheDecoded: false })]
  }))
  const dispose = () => Object.values(sources).forEach(session => session.dispose({ finishStaging: false }))
  async function plane(role: string, slice: number, abort: AbortSignal) {
    const result = await sources[role].load({ mode: 'slice', sliceAxis: 2, sliceIndex: slice, frameIndex: 0,
      maxTextureDimension: 16384, maxPixelBytes: 512 * 1024 * 1024 }, abort, value => {
      loaded.set(role, value.loaded)
      progress([...loaded.values()].reduce((sum, n) => sum + n, 0))
    })
    if (result.preview || result.sliceIndex !== slice) throw new Error('无法读取原始分辨率切片')
    return result
  }
  const doubles = (pixels: ReadingPixels) => pixels instanceof Float64Array ? pixels : Float64Array.from(pixels)
  try {
    // Every file has been fully staged by its first native axial read, including
    // cropped masks that do not intersect the initially displayed slice.
    let petWindow: [number, number] | undefined
    const roles = Object.keys(sources)
    const prepare = async (role: string) => {
      const middle = role === 'pet' && meta.native_pet ? Math.floor(meta.native_pet.slices.length / 2) : 0
      const first = await plane(role, middle, signal)
      if (role === 'pet') {
        const center = (first.windowLow + first.windowHigh) / 2
        const width = Math.max(1, first.windowHigh - first.windowLow)
        petWindow = [center - width / 2, center + width / 2]
      }
    }
    // Avoid six simultaneous file writers and decode buffers on complete PET studies.
    for (let first = 0; first < roles.length; first += 2) {
      await Promise.all(roles.slice(first, first + 2).map(prepare))
      signal.throwIfAborted()
    }
    signal.throwIfAborted()
    return {
      metadata: meta, dispose,
      async mri(slice: number, abort: AbortSignal): Promise<PsmaRegionFrame> {
        const { width, height, mri_overlay_offset: offset, overlay_shape: shape } = meta
        const size = width * height, z = slice - offset[2]
        const hasOverlay = !!shape && z >= 0 && z < shape[2]
        const [image, overlays] = await Promise.all([plane('mri', slice, abort),
          hasOverlay ? Promise.all(['mapped', 'mask', 'support'].map(role => plane(role, z, abort))) : undefined])
        const pet = new Float64Array(size), mask = new Uint8Array(size), support = new Uint8Array(size)
        if (overlays && shape) {
          embed(pet, width, overlays[0].pixels, shape, offset)
          embed(mask, width, overlays[1].pixels, shape, offset)
          embed(support, width, overlays[2].pixels, shape, offset)
          for (let i = 0; i < size; i++) {
            if (!mask[i] || !support[i] || !Number.isFinite(pet[i])) {
              pet[i] = 0
              support[i] = 0
            }
          }
        }
        return { slice, mri: doubles(image.pixels), pet, mask, support }
      },
      async pet(slice: number, abort: AbortSignal): Promise<PsmaPetFrame> {
        const { width, height, mask_shape: shape, mask_offset: offset } = meta.native_pet!
        const z = slice - (offset?.[2] ?? 0)
        const [image, crop] = await Promise.all([plane('pet', slice, abort),
          shape && offset && z >= 0 && z < shape[2] ? plane('pet-mask', z, abort) : undefined])
        const mask = crop && shape && offset ? embed(new Uint8Array(width * height), width, Uint8Array.from(crop.pixels, n => Number(n > 0)), shape, offset) : undefined
        return { slice, pixels: doubles(image.pixels), mask, window: petWindow }
      },
    }
  } catch (error) { dispose(); throw error }
}
