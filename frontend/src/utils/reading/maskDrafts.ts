import { shallowRef, type ShallowRef } from 'vue'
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
export function markSourceMasksSaved(sourceId: string, maskId?: string) {
  for (const [id, entry] of sources.get(sourceId) ?? []) if (!maskId || id === maskId) { entry.history.markSaved(); entry.revision.value++ }
  if (!maskId) markMaskFilesSaved(sourceId)
}
export function clearSourceMaskDrafts(sourceId: string) { sources.delete(sourceId); clearMaskFileState(sourceId) }
export function clearMaskDrafts() { sources.clear(); clearMaskFileState() }
