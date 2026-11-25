<script setup lang="ts">
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { imagingApi } from '../api/imaging'
import { readingApi, type ReadingSource } from '../api/reading'
import type { ImagingSeriesRecord } from '../types'
import { analysisAxis, toNativeRange } from '../utils/analysisRanges'
import type { ReadingProbe } from '../utils/reading/types'
import { originalDicomSlice } from '../utils/reading/probeMetadata'
import DwiFrameControl from './reading/DwiFrameControl.vue'

const props = defineProps<{ examinationId: number }>()
const emit = defineEmits<{ range: [value: { seriesId: number; start: number; end: number; gridId: string }] }>()
const Viewport = defineAsyncComponent(() => import('./reading/ReadingViewport.vue'))
const route = useRoute(), router = useRouter()
const visible = ref(false), rows = ref<ImagingSeriesRecord[]>([]), selected = ref<number>()
const index = ref(1), count = ref(0), loading = ref(false), error = ref('')
const frameIndex = ref<number>()
const source = ref<ReadingSource | null>(null), viewport = ref<InstanceType<typeof Viewport>>()
const probe = ref<ReadingProbe | null>(null)
const originalSlice = computed(() => originalDicomSlice(source.value, probe.value))
const choosingRange = ref(false), start = ref(1), end = ref(1)
const current = computed(() => rows.value.find(row => row.id === selected.value))
const rangeAvailable = computed(() => !!analysisAxis(source.value?.image.geometry))
const validRange = computed(() => rangeAvailable.value && !loading.value && Number.isInteger(start.value) && Number.isInteger(end.value)
  && start.value >= 1 && start.value <= end.value && end.value <= count.value)
const fallback = computed(() => !source.value && current.value && count.value ? imagingApi.previewUrl(props.examinationId, current.value.id, index.value - 1) : '')
const fallbackImage = ref('')
const pngCache = new Map<string, Blob>()
const PNG_CACHE_BYTES = 12 * 1024 * 1024
let pngCacheBytes = 0
async function readPreview(url: string, signal: AbortSignal) {
  const cached = pngCache.get(url)
  if (cached) {
    pngCache.delete(url); pngCache.set(url, cached)
    return cached
  }
  const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', signal })
  if (response.status === 401) window.dispatchEvent(new CustomEvent('pds:session-expired', { detail: 'expired' }))
  if (!response.ok) throw new Error('切片加载失败')
  const blob = await response.blob()
  if (signal.aborted) throw signal.reason
  if (blob.size <= PNG_CACHE_BYTES && !pngCache.has(url)) {
    pngCache.set(url, blob); pngCacheBytes += blob.size
    for (const [key, item] of pngCache) {
      if (pngCacheBytes <= PNG_CACHE_BYTES && pngCache.size <= 96) break
      pngCache.delete(key); pngCacheBytes -= item.size
    }
  }
  return blob
}
let version = 0, initialPosition = false
watch(visible, shown => {
  if (!shown) {
    version++
    source.value = null
    loading.value = false
    pngCache.clear()
    pngCacheBytes = 0
  }
}, { flush: 'sync' })
watch(() => visible.value && fallback.value, async (url, _, onCleanup) => {
  fallbackImage.value = ''
  if (!url || !current.value) return
  const controller = new AbortController()
  let objectUrl: string | undefined
  onCleanup(() => { controller.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl) })
  try {
    const blob = await readPreview(url, controller.signal)
    if (controller.signal.aborted) return
    objectUrl = URL.createObjectURL(blob)
    const image = new Image()
    image.src = objectUrl
    await image.decode()
    if (controller.signal.aborted) return
    fallbackImage.value = objectUrl; error.value = ''
  } catch {
    if (!controller.signal.aborted) error.value = '切片加载失败'
  }
}, { flush: 'post' })
watch(() => props.examinationId, () => { visible.value = false })
async function load() {
  const token = ++version, row = current.value
  source.value = null; probe.value = null; count.value = 0; index.value = 1; frameIndex.value = undefined; error.value = ''; loading.value = true; initialPosition = false
  if (!row) { loading.value = false; return }
  try {
    if (row.conversion_status === 'ready') {
      const catalog = await readingApi.catalog(props.examinationId, undefined, [row.id])
      if (token !== version || !visible.value) return
      source.value = catalog.sources.find(item => item.stage === 'original' && item.series_id === row.id) || null
      if (!source.value) throw new Error(catalog.warnings[0] || '影像暂不可用')
      count.value = analysisAxis(source.value.image.geometry)?.count || source.value.image.shape[2] || 1
      if (choosingRange.value && !analysisAxis(source.value.image.geometry)) throw new Error('该影像空间信息尚未确认，不能选择模型范围')
    } else {
      if (choosingRange.value) throw new Error('影像处理完成后可选择范围')
      let slices = row.slice_count
      if (!slices && row.file_format !== 'nifti') {
        const files = await imagingApi.files(props.examinationId, row.id)
        if (token !== version || !visible.value) return
        slices = files.items.length
      }
      count.value = slices
      index.value = Math.max(1, Math.ceil(count.value / 2))
      loading.value = false
    }
  } catch (cause) { if (token === version) { error.value = (cause as Error).message; loading.value = false } }
}
function ready(value: { index: number; slices: number; frameIndex: number }) {
  count.value = value.slices; position(value.index); loading.value = false
  frameIndex.value = value.frameIndex
  if (!initialPosition) {
    initialPosition = true
    if (choosingRange.value && rangeAvailable.value && source.value?.image.geometry) {
      const number = Math.max(1, Math.min(count.value, start.value))
      viewport.value?.setSlice(toNativeRange(number, number, source.value.image.geometry).start)
    }
  }
}
function selectSlice(value: number) {
  const axis = analysisAxis(source.value?.image.geometry)
  if (source.value) viewport.value?.setSlice(axis?.reverse ? axis.count - value : value - 1)
  else index.value = value
}
function position(native: number) {
  const axis = analysisAxis(source.value?.image.geometry)
  index.value = axis?.reverse ? axis.count - native : native + 1
}
watch(selected, load)
function openWorkspace() {
  if (!current.value) return
  visible.value = false
  const patientId = Number(route.params.patientId)
  const path = patientId ? '/patients/' + patientId + '/examinations/' + props.examinationId + '/reading' : '/reading'
  void router.push({ path, query: { mode: 'view', layout: 'axial', returnTo: route.fullPath, examinationId: String(props.examinationId), seriesIds: String(current.value.id), source: 'series-' + current.value.id } })
}
function open(series: ImagingSeriesRecord[], range?: { start: number; end: number }) {
  rows.value = series; visible.value = true; choosingRange.value = !!range
  start.value = range?.start || 1; end.value = range?.end || 1
  if (selected.value === series[0]?.id) void load()
  else selected.value = series[0]?.id
}
function useRange() {
  if (!current.value || !source.value?.image.geometry || !validRange.value) return
  emit('range', { seriesId: current.value.id, start: start.value, end: end.value, gridId: source.value.image.geometry.grid_id }); visible.value = false
}
defineExpose({ open })
</script>

<template>
  <ElDialog v-model="visible" :title="choosingRange ? '选择对齐范围' : '查看影像'" width="min(1000px, 95vw)" top="4vh" append-to-body destroy-on-close>
    <div class="preview-heading">
      <ElSelect v-if="rows.length > 1" v-model="selected" aria-label="查看序列"><ElOption v-for="row in rows" :key="row.id" :value="row.id" :label="row.series_description || row.series_type" /></ElSelect>
      <strong v-else>{{ current?.series_description || current?.series_type || '暂无可查看影像' }}</strong>
      <div class="preview-position"><DwiFrameControl :source="source" :frame-index="frameIndex" :disabled="loading || frameIndex === undefined" @select="viewport?.setFrame($event)" /><span v-if="source && count">从头到脚层序 {{ index }} / {{ count }}</span><span v-if="originalSlice">原始层号 {{ originalSlice.instance }}<template v-if="originalSlice.frame"> · 帧 {{ originalSlice.frame }}</template></span></div>
    </div>
    <ElAlert v-if="error" :title="error" type="warning" :closable="false" />
    <div class="preview-canvas">
      <Viewport v-if="source && visible" ref="viewport" :source="source" layout="axial" tool="navigate" :zone="1" :brush-size="5" :opacity="0" :visible-zones="[]" :show-grid="false" :color-map="source.kind === 'pet' ? 'pet-hot' : 'grayscale'" @ready="ready" @position="position" @probe="probe = $event" @loading="loading = $event" @error="error = $event; loading = false" />
      <img v-else-if="fallbackImage" :src="fallbackImage" alt="当前序列切片" @error="error = '切片加载失败'" />
      <span v-else>{{ error || '正在打开影像…' }}</span>
    </div>
    <div v-if="count && !source" class="fallback-slider"><ElSlider :model-value="index" @update:model-value="selectSlice" :min="1" :max="Math.max(2, count)" :disabled="count <= 1" :show-tooltip="false" /></div>
    <div v-if="choosingRange" class="range-picker">
      <div><span>起始层序</span><ElInputNumber v-model="start" :min="1" :max="count || undefined" :disabled="!rangeAvailable" controls-position="right" /><ElButton :disabled="loading || !rangeAvailable" @click="start = index">使用当前层</ElButton></div>
      <div><span>结束层序</span><ElInputNumber v-model="end" :min="1" :max="count || undefined" :disabled="!rangeAvailable" controls-position="right" /><ElButton :disabled="loading || !rangeAvailable" @click="end = index">使用当前层</ElButton></div>
      <p v-if="rangeAvailable">按从头到脚层序选择，包含首尾层。</p><p v-if="start > end" class="range-error">起始层序不能大于结束层序</p>
    </div>
    <template #footer><ElButton @click="visible = false">关闭</ElButton><ElButton v-if="choosingRange" type="primary" :disabled="!validRange" @click="useRange">使用此范围</ElButton><ElButton v-else type="primary" :disabled="!source" @click="openWorkspace">进入阅片工作台</ElButton></template>
  </ElDialog>
</template>

<style scoped>
.preview-position{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:5px 14px}
.preview-heading{display:flex;align-items:center;justify-content:space-between;gap:16px;margin-bottom:16px}.preview-heading strong{overflow-wrap:anywhere}.preview-heading .el-select{max-width:600px}.preview-heading span{color:#7a879a;font-size:12px;white-space:nowrap}.preview-canvas{margin:16px 0;background:#080f19;border-radius:8px;height:min(55vh,560px);min-height:280px;display:flex;align-items:center;justify-content:center;overflow:hidden;color:#8ba2ba}.preview-canvas img{max-width:100%;max-height:100%;object-fit:contain}.range-picker{display:flex;flex-wrap:wrap;gap:14px 24px}.range-picker>div{display:flex;align-items:center;gap:10px}.range-picker .el-input-number{width:125px}.range-picker p{width:100%;margin:0;font-size:12px;color:#7a879a}.range-picker .range-error{color:#d84646}@media(max-width:600px){.preview-heading{align-items:flex-start}.range-picker>div{gap:8px}.preview-canvas{height:45vh}}
</style>
