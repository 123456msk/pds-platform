import { computed, shallowRef, watch } from 'vue'
import { readingApi, type ProstateSliceRange, type ReadingGeometry, type ReadingSource } from '../../api/reading'
import { headToFootAxis, headToFootSlice } from './headToFoot'
import { maskFileState } from './maskFiles'
import { getMaskDraft, LEGACY_MASK_ID } from './maskDrafts'
import { movedMaskRange } from './maskTranslation'
import type { Vec3 } from './types'

export function workingProstateRange(item: ReadingSource | null, saved: ProstateSliceRange | null, preview = true) {
  const gland = item?.masks.find(mask => mask.zone === 'wg')
  if (!item || !gland) return saved
  const state = maskFileState(item.id)
  void state.revision.value
  const baseline = movedMaskRange(state) ?? saved
  if (!baseline) return null
  let extent = baseline
  const ids = item.masks.some(mask => mask.id)
    ? item.masks.filter(mask => ['wg', 'pz', 'tz'].includes(mask.zone)).map(mask => mask.id || mask.zone)
    : [LEGACY_MASK_ID]
  const deltas = ids.flatMap(id => {
    const draft = getMaskDraft(item.id, id)
    void draft.revision.value
    return draft.history.dirty ? [draft.history.occupancyChanges(item.image.shape as Vec3, baseline.axis)] : []
  })
  if (deltas.length) {
    const counts = baseline.occupied_counts
    let start = baseline.count, end = -1
    const occupied = Array.from({ length: baseline.count }, (_, layer) => {
      let added = 0, removed = 0
      for (const delta of deltas) { added += delta.additions[layer]!; removed += delta.removals[layer]! }
      // An older range response has no counts to prove its endpoint was erased.
      const prior = counts?.[layer] ?? Number(!!baseline.range && layer >= baseline.range.start && layer <= baseline.range.end)
      const value = added + Math.max(0, prior - (counts ? removed : 0))
      if (value > 0) { start = Math.min(start, layer); end = layer }
      return value
    })
    extent = { ...baseline, range: start <= end ? { start, end } : null, occupied_counts: counts ? occupied : undefined }
  }
  const move = preview && state.preview.value
  if (!extent.range || !move || !move.ids.includes(gland.id || gland.zone)) return extent
  const delta = move.delta[extent.axis]
  const start = Math.max(0, extent.range.start + delta), end = Math.min(extent.count - 1, extent.range.end + delta)
  return { ...extent, range: start <= end ? { start, end } : null }
}

export function glandSliceLimits(extent: ProstateSliceRange | null, geometry?: ReadingGeometry) {
  const order = headToFootAxis(geometry)
  if (!order || !extent?.range || order.axis !== extent.axis || order.count !== extent.count) return null
  const a = headToFootSlice(extent.range.start, order), b = headToFootSlice(extent.range.end, order)
  return a && b ? { start: Math.min(a.index, b.index), end: Math.max(a.index, b.index) } : null
}

export function prostateRangeCaption(extent: ProstateSliceRange | null, geometry?: ReadingGeometry) {
  const order = headToFootAxis(geometry)
  if (!extent || !order || extent.count !== order.count || extent.axis !== order.axis) return null
  if (!extent.range) return { label: '前列腺掩膜为空', title: '前列腺掩膜没有非空层面' }
  const { start, end } = extent.range
  const first = headToFootSlice(start, order), last = headToFootSlice(end, order)
  if (start > end || !first || !last) return null
  const from = Math.min(first.index, last.index), to = Math.max(first.index, last.index)
  const label = `前列腺范围 · 第 ${from === to ? from : `${from}–${to}`} 层`
  return { label, title: `${label}（从头到脚）` }
}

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
