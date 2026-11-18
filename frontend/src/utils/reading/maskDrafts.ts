import { shallowRef, type ShallowRef } from 'vue'
import type { MaskVoxelPatch, ReadingSource } from '../../api/reading'
import { SliceEditHistory } from './sliceEditHistory'
import { clearMaskFileState, markMaskFilesSaved, workingMaskDirty } from './maskFiles'

const sources = new Map<string, Map<string, { history: SliceEditHistory; revision: ShallowRef<number> }>>()
export const LEGACY_MASK_ID = '__zones__'
export function getMaskDraft(sourceId: string, maskId: string) {
  let masks = sources.get(sourceId)
  if (!masks) { masks = new Map(); sources.set(sourceId, masks) }
  let entry = masks.get(maskId)
  if (!entry) { entry = { history: new SliceEditHistory(), revision: shallowRef(0) }; masks.set(maskId, entry) }
  return entry
}
export function sourceMaskChanges(sourceId: string) {
  return Object.fromEntries([...(sources.get(sourceId) ?? [])].map(([id, entry]) => [id, entry.history.getChanges()]))
}
export function sourceMaskDirty(sourceId: string) { return workingMaskDirty(sourceId) || [...(sources.get(sourceId)?.values() ?? [])].some(entry => entry.history.dirty) }
export function sourceMaskPatch(source: ReadingSource, limit: number | undefined): MaskVoxelPatch | undefined {
  const drafts = sources.get(source.id)
  if (!limit || !drafts || workingMaskDirty(source.id)) return undefined
  const zoneById = new Map(source.masks.map(mask => [mask.id || mask.zone, mask.zone]))
  const patch: MaskVoxelPatch = {}
  let remaining = limit
  for (const [id, draft] of drafts) {
    if (!draft.history.dirty) continue
    const zone = zoneById.get(id)
    if (zone !== 'wg' && zone !== 'pz' && zone !== 'tz') return undefined
    const changes = draft.history.getUnsavedChanges(remaining)
    if (!changes?.length || patch[zone] || changes.some(change => change.label !== 0 && change.label !== 1)) return undefined
    patch[zone] = changes
    remaining -= changes.length
  }
  return remaining === limit ? undefined : patch
}
export function markSourceMasksSaved(sourceId: string, maskId?: string, preserve = false) {
  for (const [id, entry] of sources.get(sourceId) ?? []) if (!maskId || id === maskId) { entry.history.markSaved(preserve); entry.revision.value++ }
  if (!maskId) markMaskFilesSaved(sourceId)
}
export function clearSourceMaskDrafts(sourceId: string) { sources.delete(sourceId); clearMaskFileState(sourceId) }
export function clearMaskDrafts() { sources.clear(); clearMaskFileState() }
