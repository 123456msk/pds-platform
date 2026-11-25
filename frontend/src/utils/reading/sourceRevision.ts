import { nextTick, reactive } from 'vue'
import type { ReadingImage, ReadingSource } from '../../api/reading'
import { clearSourceMaskDrafts, sourceMaskDirty } from './maskDrafts'
import { clearSourceViewStates } from './readingViewState'
import { clearSourceDisplayPreferences } from './displayPreferences'
import { maskFileState } from './maskFiles'
import { releaseReadingSources } from './loadVolume'

const versions = new Map<string, { signature: string; source: ReadingSource }>()
const stale = reactive(new Set<string>())

/** Geometry and bytes both identify a volume; equal dimensions alone are insufficient. */
export function imageRevision(image: ReadingImage): string {
  const geometry = image.geometry
  const originalVersion = image.url?.includes('/model-input?') ? image.url : undefined
  return JSON.stringify([image.content_id || image.url, originalVersion, image.shape, image.spacing,
    geometry?.grid_id, geometry?.affine_lps, geometry?.spatial_verified, geometry?.contract_version, geometry?.canonical_orientation])
}

export function sourceRevision(source: ReadingSource): string {
  return JSON.stringify([imageRevision(source.image), source.masks.map(mask => [mask.id || mask.zone, imageRevision(mask)])])
}

export function canReuseReadingImage(previous: ReadingImage, incoming: ReadingImage): boolean {
  return imageRevision(previous) === imageRevision(incoming)
}

export function sourceIsStale(source: ReadingSource | null): boolean { return !!source && stale.has(source.id) }

/** Apply a catalogue atomically: old voxel edits must never be rebound to a new grid. */
export function reconcileReadingSources(sources: ReadingSource[]): void {
  const changed = sources.filter(source => {
    const previous = versions.get(source.id)
    return previous && previous.signature !== sourceRevision(source)
  })
  const blocked = changed.filter(source => sourceMaskDirty(source.id) || maskFileState(source.id).busy.value)
  if (blocked.length) {
    for (const source of blocked) stale.add(source.id)
    throw new Error('影像版本已更新。请先导出或放弃当前掩膜修改，再刷新影像；旧修改不会套用到新影像。')
  }
  const obsolete = changed.map(source => versions.get(source.id)!.source)
  for (const source of changed) {
    clearSourceMaskDrafts(source.id)
    if (!canReuseReadingImage(versions.get(source.id)!.source.image, source.image)) {
      clearSourceViewStates(source.id)
      clearSourceDisplayPreferences(source.id)
    }
  }
  for (const source of sources) {
    versions.set(source.id, { signature: sourceRevision(source), source })
    stale.delete(source.id)
  }
  if (obsolete.length) void nextTick().then(() => releaseReadingSources(obsolete, sources))
}

export function clearReadingSourceVersions(): void { versions.clear(); stale.clear() }
