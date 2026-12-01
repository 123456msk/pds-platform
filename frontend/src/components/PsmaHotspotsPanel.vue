<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowRight, MoreFilled } from '@element-plus/icons-vue'
import { useRoute } from 'vue-router'
import { ApiError } from '../api/client'
import { hotspotsApi, type HotspotResult } from '../api/hotspots'
import type { AnalysisJob } from '../api/workflow'
import { recordEditingState } from '../utils/recordEditing'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
import { usePsmaRegion } from '../utils/reading/psmaRegion'
import PsmaRegionViewer from './PsmaRegionViewer.vue'

const props = defineProps<{ examinationId: number; alignmentJob?: AnalysisJob; originalSeries?: Record<string, number | null> }>()
const route = useRoute()
const result = ref<HotspotResult>(), busy = ref(false), error = ref('')
const readerOpen = ref(false), targetsBusy = ref(false), targetsError = ref('')
const requestedTargets = new Set<string>()
let pollTimer: ReturnType<typeof setTimeout> | undefined
let disposed = false, context = 0, loadGeneration = 0
const running = computed(() => ['queued', 'running'].includes(result.value?.status || '') && !result.value?.retry_available)
const ready = computed(() => result.value?.status === 'succeeded' && result.value?.display_mode === 'heatmap')
const legacy = computed(() => result.value?.status === 'succeeded' && result.value?.display_mode !== 'heatmap')
const targets = computed(() => (result.value?.targets || []).filter(target => target.included !== false))
const targetsReady = computed(() => result.value?.targets_status === 'ready')
const targetIssue = computed(() => targetsError.value || (result.value?.targets_status === 'failed'
  ? result.value.targets_error || '靶点定位失败' : ''))
const regionNotice = computed(() => {
  const value = result.value
  if (!value) return ''
  const messages: string[] = []
  if (value.manual_mask_revision) messages.push('当前使用医生修订后的前列腺轮廓。')
  return messages.join(' ')
})
const targetsRunning = computed(() => result.value?.targets_status === 'running'
  || result.value?.targets_status === 'pending' && !!result.value.targets_revision)
const editable = computed(() => !recordEditingState.readonly.value && !!result.value?.can_generate)
const canGenerate = computed(() => editable.value && !running.value && !busy.value && !targetsBusy.value)
const imageRevision = computed(() => ready.value ? result.value?.revision : undefined)
const source = computed(() => ({
  examinationId: props.examinationId, revision: imageRevision.value, legacy: () => result.value,
  initialTarget: () => targets.value.find(target => target.id === route.query.target),
}))
const originalReading = computed(() => {
  const mri = props.originalSeries?.t2w, pet = props.originalSeries?.pet
  return { path: route.path.replace(/\/analysis\/?$/, '/reading'), query: {
    kinds: 't2w,pet', returnTo: route.fullPath,
    ...(mri && pet ? { seriesIds: `${mri},${pet}`, source: `series-${mri}`, layout: 'compare' } : {}),
  } }
})
const { metadata, preparingVolumes, volumesReady, frame, requestedSlice, busy: imageBusy, error: imageError, errorStatus, setSlice, retry,
  petFrame, requestedPetSlice, petBusy, petError, setPetSlice, retryPet, rangeLoading, rangeError, requestFullRange } = usePsmaRegion(
  () => source.value, () => readerOpen.value,
)

function clearPoll() { if (pollTimer) clearTimeout(pollTimer); pollTimer = undefined }
let openedTarget = ''
function accept(value: HotspotResult) {
  const changed = value.revision !== result.value?.revision
  const previous = result.value
  result.value = value
  if (changed) {
    targetsError.value = ''
    requestedTargets.clear()
  }
  if (previous && ready.value && (changed || previous.status !== 'succeeded')) notifyStatisticsUpdated()
  if (!ready.value) readerOpen.value = false
  const target = typeof route.query.target === 'string' ? route.query.target : ''
  if (target && ready.value && openedTarget !== target && targets.value.some(item => item.id === target)
      && (!route.query.heatmap || route.query.heatmap === (value.review_revision || value.revision))) {
    openedTarget = target
    readerOpen.value = true
  }
}
function poll() {
  clearPoll()
  if (!disposed && (running.value || targetsRunning.value)) pollTimer = setTimeout(load, 1500)
}
async function load() {
  clearPoll()
  const version = ++loadGeneration, current = context
  try {
    const value = await hotspotsApi.get(props.examinationId)
    if (disposed || current !== context || version !== loadGeneration) return
    accept(value); error.value = ''; void ensureTargets()
  } catch (e) {
    if (disposed || current !== context || version !== loadGeneration) return
    error.value = (e as Error).message
  }
  poll()
}
async function generate(force = false) {
  if (!canGenerate.value || !result.value?.alignment_job_id) return
  const current = context, eid = props.examinationId, job = result.value.alignment_job_id
  const previousRevision = result.value.revision
  busy.value = true; error.value = ''; clearPoll(); ++loadGeneration
  try {
    const value = await hotspotsApi.generate(eid, job, force)
    if (disposed || current !== context) return
    accept(value); poll(); void ensureTargets()
  } catch (e) {
    if (disposed || current !== context) return
    if (e instanceof ApiError && e.status === 0) {
      // The connection can drop after the server has accepted the job.
      await load()
      if (disposed || current !== context || running.value || result.value?.revision !== previousRevision) return
    }
    error.value = (e as Error).message
  }
  finally { if (!disposed && current === context) busy.value = false }
}
function ensureTargets() {
  if (!ready.value || !editable.value || !result.value?.revision || targetsReady.value || targetsRunning.value
      || result.value.targets_status === 'failed' || requestedTargets.has(result.value.revision)) return
  return requestTargets()
}
async function requestTargets() {
  const revision = result.value?.revision
  if (!ready.value || !editable.value || !revision || targetsBusy.value || targetsRunning.value) return
  requestedTargets.add(revision)
  const current = context, eid = props.examinationId
  targetsBusy.value = true; targetsError.value = ''; clearPoll(); ++loadGeneration
  try {
    const value = await hotspotsApi.targets(eid, revision)
    if (disposed || current !== context || revision !== result.value?.revision) return
    accept(value)
  } catch (e) {
    if (!disposed && current === context && revision === result.value?.revision) targetsError.value = (e as Error).message
  } finally {
    if (!disposed && current === context) { targetsBusy.value = false; poll() }
  }
}
function openReader() {
  if (!source.value.revision || busy.value) return
  readerOpen.value = true
}
async function retryReader() {
  const revision = source.value.revision
  if (errorStatus.value === 409) await load()
  if (!disposed && readerOpen.value && source.value.revision === revision) void retry()
}
// Workflow refresh replaces job objects. A stable scalar key preserves the
// displayed result and selection while its actual source version is unchanged.
watch(() => `${props.examinationId}:${props.alignmentJob?.id ?? ''}:${props.alignmentJob?.result.revision?.id ?? ''}:${props.alignmentJob?.status ?? ''}`, () => {
  ++context; ++loadGeneration; clearPoll(); busy.value = false; targetsBusy.value = false
  readerOpen.value = false; targetsError.value = ''; requestedTargets.clear(); result.value = undefined; error.value = ''
  void load()
}, { immediate: true })
onBeforeUnmount(() => {
  disposed = true; ++context; ++loadGeneration; clearPoll()
})
</script>
<template>
  <section class="content-panel psma-heatmap">
    <div class="psma-summary">
      <div>
        <h2>PSMA 摄取与靶点</h2>
        <p v-if="busy" role="status">正在提交热力图任务…</p>
        <p v-else-if="ready">查看完整 MRI、PET 及前列腺内的摄取热力图<span v-if="targetsReady"> · {{ targets.length }} 个靶点</span></p>
        <p v-else-if="running" role="status">{{ result?.stage || '正在生成热力图' }}</p>
        <p v-else-if="alignmentJob?.result.pet_alignment_status === 'reference_unverified'">{{ alignmentJob.result.pet_alignment_reason }}</p>
        <p v-else-if="result?.status === 'stale'">对齐或前列腺轮廓已更新，请重新生成。</p>
        <p v-else-if="legacy">当前结果为旧版热点，请生成连续热力图。</p>
        <p v-else-if="result?.can_generate">生成前列腺区域的 PET 摄取图和靶点。</p>
        <p v-else>完成跨模态对齐后即可查看。</p>
      </div>
      <div class="psma-actions">
        <template v-if="ready">
          <ElButton type="primary" :icon="ArrowRight" :disabled="!source.revision || busy" @click="openReader">查看影像与靶点</ElButton>
          <ElDropdown v-if="editable" trigger="click" @command="generate(true)">
            <ElButton :icon="MoreFilled" :disabled="!canGenerate" aria-label="更多操作" />
            <template #dropdown><ElDropdownMenu><ElDropdownItem command="regenerate">重新计算</ElDropdownItem></ElDropdownMenu></template>
          </ElDropdown>
        </template>
        <ElButton v-else-if="result?.can_generate" type="primary" :loading="busy || running" :disabled="!canGenerate" @click="generate()">
          {{ result.status === 'failed' || result.retry_available ? '重试生成' : '生成热力图' }}
        </ElButton>
      </div>
    </div>
    <ElAlert v-if="error || result?.status === 'failed'" :title="error || result?.error || '热力图生成失败'" type="error" :closable="false" />
    <ElAlert v-else-if="result?.retry_available" title="任务长时间未完成，可重新生成。" type="warning" :closable="false" />
  </section>

  <ElDialog
    v-model="readerOpen"
    class="psma-region-dialog"
    title="PSMA 摄取与靶点"
    fullscreen
    append-to-body
    destroy-on-close
    :show-close="false"
    :close-on-click-modal="false"
  >
    <PsmaRegionViewer
      v-if="readerOpen && source.revision"
      :key="source.revision"
      :initial-target="String(route.query.target || '')"
      :metadata="metadata"
      :preparing-volumes="preparingVolumes"
      :volumes-ready="volumesReady"
      :frame="frame"
      :slice="requestedSlice"
      :pet-frame="petFrame"
      :pet-slice="requestedPetSlice"
      :pet-loading="petBusy"
      :pet-error="petError"
      :range-loading="rangeLoading"
      :range-error="rangeError"
      :targets="targets"
      :loading="imageBusy"
      :error="imageError"
      :can-retry-targets="editable"
      :target-loading="targetsBusy || targetsRunning"
      :target-error="targetIssue"
      :notice="regionNotice"
      :original-reading="originalReading"
      @slice="setSlice"
      @pet-slice="setPetSlice"
      @retry="retryReader"
      @retry-pet="retryPet"
      @full-range="requestFullRange"
      @retry-targets="requestTargets"
      @back="readerOpen = false"
    />
  </ElDialog>
</template>

<style scoped>
.psma-heatmap{padding:18px 22px;margin:20px 0}
.psma-summary,.psma-actions{display:flex;align-items:center;gap:12px}
.psma-summary{justify-content:space-between;flex-wrap:wrap}
.psma-summary h2{font-size:16px;margin:0}
.psma-summary p{font-size:13px;color:#607186;margin:6px 0 0}
.psma-heatmap .el-alert{margin-top:14px}
:global(.psma-region-dialog.el-dialog){padding:0;margin:0;min-height:100dvh}
:global(.psma-region-dialog .el-dialog__header){position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);padding:0;margin:0}
:global(.psma-region-dialog .el-dialog__body){padding:0}
</style>
