import { computed, shallowRef, watch } from 'vue'
import { readingApi, type ProstateSliceRange, type ReadingSource } from '../../api/reading'

export function useProstateRange(
  getSource: () => ReadingSource | null,
  isReady: () => boolean,
  requests = new Map<string, Promise<ProstateSliceRange | null>>(),
) {
  const range = shallowRef<ProstateSliceRange | null>(null)
  const scope = computed(() => {
    const item = getSource()
    if (!isReady() || !item?.examination_id || !item.job_id || !['segmentation', 'alignment'].includes(item.stage)) return null
    const mask = item.masks.find(value => value.zone === 'wg')
    if (!mask) return null
    return {
      examId: item.examination_id,
      jobId: item.job_id,
      kind: item.kind,
      revision: item.mask_revision ?? '',
      mask: mask.content_id || mask.url,
      grid: item.image.geometry?.grid_id,
    }
  })
  // This optional annotation loads only after the image can already be viewed.
  watch(scope, (value, _, onCleanup) => {
    range.value = null
    if (!value) return
    let current = true
    onCleanup(() => { current = false })
    const key = JSON.stringify(value)
    let pending = requests.get(key)
    if (!pending) {
      pending = readingApi.prostateRange(value.examId, value.jobId, value.kind, value.revision).catch(() => {
        requests.delete(key)
        return null
      })
      requests.set(key, pending)
      if (requests.size > 32) requests.delete(requests.keys().next().value!)
    }
    void pending.then(result => { if (current) range.value = result })
  }, { immediate: true })
  return range
}
