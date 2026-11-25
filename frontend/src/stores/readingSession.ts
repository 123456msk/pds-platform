import { nextTick, reactive, ref, shallowRef } from 'vue'
import { defineStore } from 'pinia'
import type { ReadingSource } from '../api/reading'
import { clearExternalImportCache, disposeExternalImages } from '../utils/reading/externalImport'
import { clearExternalEdits } from '../utils/reading/externalMasks'
import { clearReadingDataCache, releaseReadingSources } from '../utils/reading/loadVolume'
import { clearMaskDrafts, clearSourceMaskDrafts, sourceMaskDirty } from '../utils/reading/maskDrafts'
import { clearReadingViewStates, clearSourceViewStates } from '../utils/reading/readingViewState'
import { clearDisplayPreferences, clearSourceDisplayPreferences } from '../utils/reading/displayPreferences'
import { resetLocalWorkspaceDestination } from '../utils/reading/workspacePersistence'
import { clearReadingSourceVersions } from '../utils/reading/sourceRevision'

/** Local File handles only: no pixel buffers, patient writes, or persistent upload. */
export const useReadingSessionStore = defineStore('readingSession', () => {
  const sources = shallowRef<ReadingSource[]>([])
  const warnings = ref<string[]>([])
  const displayStates=reactive<Record<string,unknown>>({})
  const selectedId = ref('')
  const unexported = reactive(new Set<string>())
  function hasUnsavedChanges() {
    return unexported.size > 0 || sources.value.some(source => sourceMaskDirty(source.id))
  }
  function append(items: ReadingSource[], notices: string[]) {
    sources.value = [...sources.value, ...items]
    warnings.value = [...new Set([...warnings.value, ...notices])]
    if (!selectedId.value) selectedId.value = items[0]?.id || ''
  }
  function setSources(items: ReadingSource[]) {
    sources.value = items
    if (!items.some(source => source.id === selectedId.value)) selectedId.value = items[0]?.id || ''
  }
  function remove(id: string) {
    unexported.delete(id);delete displayStates[id]
    const removed = sources.value.filter(item => item.id === id)
    removed.forEach(source => { clearExternalEdits(source); clearSourceMaskDrafts(source.id); clearSourceViewStates(source.id); clearSourceDisplayPreferences(source.id) })
    sources.value = sources.value.filter(item => item.id !== id)
    if (selectedId.value === id) selectedId.value = sources.value[0]?.id || ''
    // Let dependent viewports stop their workers before deleting staged File handles.
    void nextTick().then(async () => { await releaseReadingSources(removed); await disposeExternalImages(removed) })
  }
  function reset(endedScope?: string) {
    resetLocalWorkspaceDestination()
    clearReadingSourceVersions()
    for (const id of Object.keys(displayStates)) delete displayStates[id]
    sources.value = []; warnings.value = []; selectedId.value = ''; unexported.clear()
    clearExternalEdits(); clearMaskDrafts(); clearReadingViewStates(); clearDisplayPreferences()
    const unmounted = nextTick()
    return Promise.all([unmounted.then(() => clearReadingDataCache(endedScope)), clearExternalImportCache(unmounted)])
  }
  return { sources, displayStates, warnings, selectedId, unexported, hasUnsavedChanges, append, setSources, remove, reset }
})
