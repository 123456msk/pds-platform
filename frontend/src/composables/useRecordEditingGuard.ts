import { onBeforeUnmount, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { detailResource, OPEN_DETAIL_EVENT } from '../utils/detailTabs'
import { activateRecordEditing, focusRecordEditingOwner, recordEditingState } from '../utils/recordEditing'

/** Call once in AppLayout. Business views consume recordEditingState only. */
export function useRecordEditingGuard() {
  const route = useRoute()
  const router = useRouter()
  const stop = watch(() => route.fullPath, path => activateRecordEditing(detailResource(path)), { immediate: true, flush: 'sync' })
  function navigate(event: Event) {
    const path = (event as CustomEvent<unknown>).detail
    if (typeof path === 'string' && detailResource(path)) void router.push(path).catch(() => undefined)
  }
  function restore(event: PageTransitionEvent) {
    if (event.persisted && recordEditingState.status.value === 'lost') window.location.reload()
  }
  window.addEventListener(OPEN_DETAIL_EVENT, navigate)
  window.addEventListener('pageshow', restore)
  onBeforeUnmount(() => {
    stop(); window.removeEventListener(OPEN_DETAIL_EVENT, navigate); window.removeEventListener('pageshow', restore)
    activateRecordEditing(null)
  })
  return {
    ...recordEditingState,
    focusOwner: focusRecordEditingOwner,
  }
}
