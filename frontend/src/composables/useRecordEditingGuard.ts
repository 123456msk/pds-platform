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
  window.addEventListener(OPEN_DETAIL_EVENT, navigate)
  onBeforeUnmount(() => { stop(); window.removeEventListener(OPEN_DETAIL_EVENT, navigate); activateRecordEditing(null) })
  return {
    ...recordEditingState,
    focusOwner: focusRecordEditingOwner,
  }
}
