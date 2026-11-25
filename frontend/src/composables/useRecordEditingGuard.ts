import { onBeforeUnmount, watch } from 'vue'
import { useRoute } from 'vue-router'
import { detailResource } from '../utils/detailTabs'
import { activateRecordEditing, focusRecordEditingOwner, recordEditingState } from '../utils/recordEditing'

/** Call once in AppLayout. Business views consume recordEditingState only. */
export function useRecordEditingGuard() {
  const route = useRoute()
  const stop = watch(() => route.fullPath, path => activateRecordEditing(detailResource(path)), { immediate: true, flush: 'sync' })
  function restore(event: PageTransitionEvent) {
    if (event.persisted && recordEditingState.status.value === 'lost') window.location.reload()
  }
  window.addEventListener('pageshow', restore)
  onBeforeUnmount(() => {
    stop(); window.removeEventListener('pageshow', restore)
    activateRecordEditing(null)
  })
  return {
    ...recordEditingState,
    focusOwner: focusRecordEditingOwner,
  }
}
