<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ArrowRight, MoreFilled } from '@element-plus/icons-vue'
import { useRoute } from 'vue-router'
import { ApiError } from '../api/client'
import { hotspotsApi, type HotspotResult } from '../api/hotspots'
import { isOneClickActive, type AnalysisJob, type OneClickRun } from '../api/workflow'
import { recordEditingState } from '../utils/recordEditing'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
import { usePsmaRegion } from '../utils/reading/psmaRegion'
import PsmaRegionViewer from './PsmaRegionViewer.vue'

const props = defineProps<{ examinationId: number; alignmentJob?: AnalysisJob; originalSeries?: Record<string, number | null>; oneClick?: OneClickRun | null }>()
const emit = defineEmits<{ 'completion-change': [complete: boolean] }>()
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
const complete = computed(() => ready.value && targetsReady.value)
const processing = computed(() => busy.value || running.value || (ready.value && (targetsBusy.value || targetsRunning.value)))
const statusText = computed(() => {
  if (!result.value) return error.value ? '读取失败' : '读取中'
  if (busy.value) return '提交中'
  if (complete.value) return '已完成'
  if (ready.value) {
    if (targetIssue.value) return '靶点定位失败'
    return processing.value ? '靶点定位中' : '待定位靶点'
  }
  if (result.value.retry_available) return '待重试'
  if (running.value) return result.value.status === 'queued' ? '排队中' : '生成热力图中'
  if (result.value.status === 'failed') return '热力图失败'
  if (result.value.status === 'stale' || legacy.value) return '待更新'
  return '待运行'
})
watch(complete, value => emit('completion-change', value), { immediate: true })
const automatic = computed(() => isOneClickActive(props.oneClick))
const automaticHotspots = computed(() => automatic.value && ['hotspots', 'targets', 'report'].includes(props.oneClick!.phase))
const editable = computed(() => !automatic.value && !recordEditingState.readonly.value && !!result.value?.can_generate)
const canGenerate = computed(() => editable.value && !running.value && !busy.value && !targetsBusy.value)
const imageRevision = computed(() => ready.value ? result.value?.revision : undefined)
const timingLabels: Record<string, string> = {
  verify_artifacts: '校验对齐产物', read_volumes: '读取影像与掩膜', map_heatmap: '映射 PET 摄取',
  locate_targets: '定位靶点', prepare_viewer: '准备阅片影像',
}
const timings = computed(() => {
  const values = { ...result.value?.timings_seconds }
  if (result.value?.targets_elapsed_seconds != null) values.locate_targets = result.value.targets_elapsed_seconds
  return Object.entries(timingLabels).flatMap(([key, label]) => values[key] != null ? [{ label, seconds: values[key] }] : [])
})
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
  if (!disposed && (running.value || targetsRunning.value || automaticHotspots.value)) pollTimer = setTimeout(load, 1500)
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
watch(() => [props.oneClick?.id, props.oneClick?.phase, props.oneClick?.status] as const, (next, previous) => {
  if (next.some((value, index) => value !== previous[index])) void load()
})
onBeforeUnmount(() => {
  disposed = true; ++context; ++loadGeneration; clearPoll()
})
</script>
<template>
  <section class="flow-card psma-card"
    :class="{ 'is-complete': complete, 'is-active': processing, 'is-failed': !!error || result?.status === 'failed' || !!targetIssue }"
    aria-labelledby="psma-heading">
    <div class="flow-card-heading">
      <span class="flow-number">04</span>
      <h3 id="psma-heading" class="flow-card-title">PSMA 摄取与靶点</h3>
      <span class="flow-status" role="status">{{ statusText }}</span>
      <p class="flow-description">生成前列腺内的 PSMA 摄取热图，标出供医生复核的候选高摄取区域。</p>
    </div>
    <div class="psma-result">
      <p v-if="ready">热力图已生成<span v-if="targetsReady"> · {{ targets.length }} 个靶点</span></p>
      <p v-else-if="running" role="status">{{ result?.stage || '正在生成热力图' }}</p>
      <p v-else-if="result?.status === 'stale'">对齐或前列腺轮廓已更新，请重新生成。</p>
      <p v-else-if="legacy">当前结果为旧版热点，请生成连续热力图。</p>
      <p v-else-if="alignmentJob?.result.pet_alignment_status === 'reference_unverified'">{{ alignmentJob.result.pet_alignment_reason || 'CT 与 PET 的空间关系尚未核验。' }}</p>
      <p v-else-if="alignmentJob?.result.pet_alignment_status === 'mask_outside_fov'">映射掩膜位于 PET 视野外，请核对对齐结果。</p>
      <p v-else-if="result && !result.alignment_job_id">等待质心对齐完成</p>
      <ElAlert v-if="error || result?.status === 'failed' || (ready && targetIssue)" :title="error || targetIssue || result?.error || '热力图生成失败'" type="error" :closable="false" />
      <ElAlert v-else-if="result?.retry_available" title="任务长时间未完成，可重新生成。" type="warning" :closable="false" />
    </div>
    <div class="flow-card-footer">
      <div v-if="result?.elapsed_seconds != null || timings.length" class="psma-duration">
        <span v-if="result?.elapsed_seconds != null">生成耗时 {{ result.elapsed_seconds }} 秒</span>
        <details v-if="timings.length" class="psma-timing">
          <summary>分阶段耗时</summary>
          <ul>
            <li v-for="{ label, seconds } in timings" :key="label">
              <span>{{ label }}</span><time :datetime="`PT${seconds}S`">{{ seconds }} 秒</time>
            </li>
          </ul>
        </details>
      </div>
      <div class="psma-actions">
        <template v-if="ready">
          <ElButton type="primary" :icon="ArrowRight" :disabled="!source.revision || busy" @click="openReader">查看影像与靶点</ElButton>
          <ElButton v-if="targetIssue && editable" text type="primary" :disabled="targetsBusy || targetsRunning || busy" @click="requestTargets">重试靶点定位</ElButton>
          <ElDropdown v-if="editable" trigger="click" @command="generate(true)">
            <ElButton :icon="MoreFilled" :disabled="!canGenerate" aria-label="更多操作" />
            <template #dropdown><ElDropdownMenu><ElDropdownItem command="regenerate">重新计算</ElDropdownItem></ElDropdownMenu></template>
          </ElDropdown>
        </template>
        <ElButton v-else-if="error && !result" @click="load">重新加载</ElButton>
        <ElButton v-else type="primary" :loading="busy || running" :disabled="!canGenerate" @click="generate()">
          {{ result?.status === 'failed' || result?.retry_available ? '重试生成' : '生成热图与靶点' }}
        </ElButton>
      </div>
    </div>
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
.psma-result p { margin: 0 0 10px; color: #50677c; font-size: 13px; }
.psma-result .el-alert { margin: 0 0 10px; }
.psma-duration { display: flex; align-items: baseline; flex-wrap: wrap; gap: 6px 10px; min-width: 0; font-size: 12px; color: #536b82; }
.psma-timing summary { cursor: pointer; color: #2467a8; }
.psma-timing[open], .psma-duration:has(.psma-timing[open]) { flex-basis: 100%; }
.psma-timing ul { list-style: none; padding: 0; margin: 7px 0 0; }
.psma-timing li { display: flex; justify-content: space-between; gap: 8px 16px; padding: 5px 0; border-bottom: 1px solid #edf0f4; }
.psma-timing li:last-child { border: 0; }
.psma-timing time { font-variant-numeric: tabular-nums; }
.psma-actions { display: flex; align-items: center; justify-content: flex-end; flex-wrap: wrap; gap: 8px; margin-left: auto; }
.psma-actions .el-button + .el-button { margin-left: 0; }
:global(.psma-region-dialog.el-dialog){padding:0;margin:0;min-height:100dvh}
:global(.psma-region-dialog .el-dialog__header){position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%);padding:0;margin:0}
:global(.psma-region-dialog .el-dialog__body){padding:0}
</style>
