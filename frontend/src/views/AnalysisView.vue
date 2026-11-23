<script setup lang="ts">
import { computed, reactive, ref, watch, onMounted, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { View, ArrowRight, Download, Delete } from '@element-plus/icons-vue'
import { recordEditingState } from '../utils/recordEditing'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
import { imagingApi } from '../api/imaging'
import SeriesPreviewDialog from '../components/SeriesPreviewDialog.vue'
import WorkflowHeader from '../components/WorkflowHeader.vue'
import AnalysisResultViewer from '../components/AnalysisResultViewer.vue'
import PsmaHotspotsPanel from '../components/PsmaHotspotsPanel.vue'
import { workflowApi, canEnterAnalysis, type Workflow, type AnalysisJob, type AnalysisDeletionPlan } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'
import { analysisAxis, toNativeRange, toDisplayRange, sameNativeRange } from '../utils/analysisRanges'

const clock = ref(Date.now()), submittingPhase = ref(''), confirmingJob = ref<number>()
let clockTimer: ReturnType<typeof setInterval> | undefined
onMounted(() => { clockTimer = setInterval(() => { clock.value = Date.now() }, 1000) })
onBeforeUnmount(() => { if (clockTimer) clearInterval(clockTimer) })
function seconds(value: number) { const n = Math.max(0, Math.floor(value)); return n < 60 ? `${n} 秒` : `${Math.floor(n / 60)} 分 ${n % 60} 秒` }
function phaseDuration(value: number) {
  if (value < 1) return `${Math.round(Math.max(0, value) * 1000)} 毫秒`
  return value < 60 ? `${Math.round(value * 10) / 10} 秒` : seconds(value)
}
function elapsed(job?: AnalysisJob) {
  if (!job) return ''
  const execution = job.execution
  const queued = job.status === 'queued'
  const growing = queued || job.status === 'running'
  const extra = growing && execution?.measured_at ? Math.max(0, clock.value / 1000 - execution.measured_at) : 0
  const measured = queued ? execution?.queue_seconds : execution?.elapsed_seconds
  return measured === undefined ? '' : `${queued ? '已排队' : growing ? '已运行' : '耗时'} ${seconds(measured + extra)}`
}
function device(job?: AnalysisJob) {
  const execution = job?.execution
  if (execution?.device === 'cuda') return `GPU · ${execution.device_name || 'CUDA'}`
  if (execution?.device === 'cpu') return 'CPU'
  return job?.status === 'queued' ? '等待执行' : job?.status === 'running' ? '正在检测设备' : '设备未记录'
}
const recordReadonly = recordEditingState.readonly
const route = useRoute(), router = useRouter(), eid = Number(route.params.examinationId)
const header = ref<InstanceType<typeof WorkflowHeader>>(), state = ref<Workflow>(), busy = ref(false)
const imports = useImagingImportsStore()
const analysisAvailable = computed(() => canEnterAnalysis(state.value, imports.activeTasks.some(task => task.examinationId === eid)))
const preview = ref<InstanceType<typeof SeriesPreviewDialog>>(), previewLoading = ref('')
const models = reactive<Record<string, string>>({}), ranges = reactive({ mri_start: 1, mri_end: 1, ct_start: 1, ct_end: 1 })
const clinical = reactive<{ psa?: number; ft_psa?: number }>({})
const phases = ['segmentation', 'alignment', 'prediction']
const names: Record<string, string> = { segmentation: '前列腺分割', alignment: '跨模态对齐', prediction: '风险评估' }
const descriptions: Record<string, string> = { segmentation: '查看并调整前列腺及分区掩膜', alignment: '核对各模态的掩膜位置与覆盖范围', prediction: '结合影像特征和临床资料生成评估结果' }
const verbs: Record<string, string> = { segmentation: '开始分割', alignment: '开始对齐', prediction: '开始评估' }
const active = computed(() => Object.values(state.value?.stages || {}).some(job => ['queued', 'running'].includes(job.status)))
const locked = computed(() => recordReadonly.value || !analysisAvailable.value || active.value || state.value?.archived || busy.value)
const previewMode = ref<'review' | 'history'>('review')
const viewJob = ref<AnalysisJob>(), historyPhase = ref('all')
const deletion = ref<AnalysisDeletionPlan>(), deleting = ref(false), deletionLoading = ref<number>()
const historyTable = ref<{ clearSelection(): void }>()
const historyOpened = ref(false)
const selectedJobIds = ref<number[]>([])
const pendingCleanup = ref<{id:number;job_no:string}[]>([]), cleaning = ref(false)
const deleteVisible = computed({ get: () => !!deletion.value, set: value => { if (!value && !deleting.value) deletion.value = undefined } })
const rangeGrid = reactive<Record<string, string>>({}), rangeNeedsReview = reactive({ mri: false, ct: false })
const history = computed(() => {
  const jobs = state.value?.jobs || [], byId = new Map(jobs.map(job => [job.id, job]))
  const groups = new Map<number, AnalysisJob>()
  for (const job of jobs) {
    let root = job
    const seen = new Set<number>()
    while (root.result.edited_from_job_id && !seen.has(root.id)) {
      seen.add(root.id)
      const parent = byId.get(Number(root.result.edited_from_job_id))
      if (!parent) break
      root = parent
    }
    const key = Number(job.result.analysis_run_id || root.id)
    if (!groups.has(key) || groups.get(key)!.id < job.id) groups.set(key, job)
  }
  return [...groups.values()].filter(job => historyPhase.value === 'all' || phaseOf(job) === historyPhase.value)
})
const resultVisible = computed({ get: () => !!viewJob.value, set: value => { if (!value) viewJob.value = undefined } })
function needsConfirmation(job: AnalysisJob) {
  return ['segmentation', 'alignment'].includes(phaseOf(job)) && job.result.review_status !== 'confirmed'
}
function complete(job?: AnalysisJob) {
  return job?.status === 'succeeded' && !needsConfirmation(job)
}
const statusText = (job?: AnalysisJob) => job?.is_current === false ? '旧版本' : !job ? '未开始' : job.status === 'succeeded' ? (phaseOf(job) === 'prediction' ? '已完成' : complete(job) ? '已确认' : '待确认') : ({ queued: '排队中', running: '执行中', failed: '失败', canceled: '已取消' }[job.status] || job.status)
const statusType = (job?: AnalysisJob) => job?.is_current === false ? 'info' : job?.status === 'failed' ? 'danger' : complete(job) ? 'success' : job?.status === 'succeeded' ? 'warning' : 'info'
function phaseOf(job: AnalysisJob) { return job.phase || job.result.phase || Object.keys(job.provider_snapshot).filter(key => phases.includes(key)).sort((a, b) => phases.indexOf(b) - phases.indexOf(a))[0] || '' }
function modelLabel(job: AnalysisJob) { const phase = phaseOf(job), model = job.provider_snapshot[phase]; const option = state.value?.model_stages.find(stage => stage.id === phase)?.options.find(option => option.id === model?.id); return model ? (option?.name || model.id) + ' · v' + model.version : '—' }
function dateLabel(value?: string) { if (!value) return '—'; return new Date(value).toLocaleString('zh-CN', { hour12: false }) }
function geometry(kind: string) { return state.value?.series.find(row => row.id === state.value?.selected_series[kind])?.geometry }
function slices(kind: string) { return analysisAxis(geometry(kind))?.count || 1 }
function rangeLabel(job: AnalysisJob, kind: 'mri' | 'ct') {
  const native = job.ranges?.[kind === 'mri' ? 'mri_range' : 'ct_range'], recorded = native?.head_to_foot_range
  if (recorded?.index_base === 1 && recorded.order === 'head_to_foot' && Number.isInteger(recorded.start)
    && Number.isInteger(recorded.end) && recorded.start >= 1 && recorded.end >= recorded.start) return `${recorded.start}–${recorded.end}`
  // Historical labels must come from the job's saved geometry, never today's selection.
  return '未记录'
}
let initialized = false
function loaded(value: Workflow) {
  if (!value.model_stages.length && state.value) value = { ...value, model_stages: state.value.model_stages }
  state.value = value
  selectedJobIds.value = selectedJobIds.value.filter(id => value.jobs.some(job => job.id === id))
  for (const stage of value.model_stages) if (!models[stage.id]) models[stage.id] = value.stages[stage.id]?.provider_snapshot[stage.id]?.id || stage.default_id
  if (!initialized) {
    Object.assign(clinical, value.clinical)
    initialized = true
  }
  const saved = value.stages.alignment?.ranges
  for (const kind of ['mri', 'ct'] as const) {
    const source = geometry(kind === 'mri' ? 't2w' : 'ct')
    if (!analysisAxis(source) || rangeGrid[kind] === source!.grid_id) continue
    const native = saved?.[kind === 'mri' ? 'mri_range' : 'ct_range']
    let draft: { start: number; end: number } | undefined
    try {
      const stored = JSON.parse(localStorage.getItem(rangeStorageKey(kind)) || 'null')
      if (stored && Number.isInteger(stored.start) && Number.isInteger(stored.end) && stored.start >= 1 && stored.end >= stored.start && stored.end <= slices(kind === 'mri' ? 't2w' : 'ct')) draft = stored
    } catch { /* A corrupt or unavailable local preference must not block analysis. */ }
    const display = draft || toDisplayRange(native, source)
    rangeNeedsReview[kind] = !!native && !display
    ranges[kind === 'mri' ? 'mri_start' : 'ct_start'] = display?.start ?? 1
    ranges[kind === 'mri' ? 'mri_end' : 'ct_end'] = display?.end ?? 1
    rangeGrid[kind] = source!.grid_id
  }
  void refreshCleanup()
}
function rangeStorageKey(kind: 'mri' | 'ct') {
  const selected = kind === 'mri' ? 't2w' : 'ct'
  return `pds:analysis-range:${eid}:${selected}:${state.value?.selected_series[selected]}:${geometry(selected)?.grid_id || 'unknown'}`
}
watch(() => [ranges.mri_start, ranges.mri_end, ranges.ct_start, ranges.ct_end], () => {
  for (const kind of ['mri', 'ct'] as const) {
    if (!rangeGrid[kind]) continue
    const start = ranges[kind === 'mri' ? 'mri_start' : 'ct_start'], end = ranges[kind === 'mri' ? 'mri_end' : 'ct_end']
    if (Number.isInteger(start) && Number.isInteger(end)) try { localStorage.setItem(rangeStorageKey(kind), JSON.stringify({ start, end })) } catch { /* Optional draft persistence. */ }
  }
})
function workflowUpdated(event: Event) {
  const detail = (event as CustomEvent<{ examinationId: number; workflow: Workflow }>).detail
  if (detail?.examinationId === eid) loaded(detail.workflow)
}
onMounted(() => window.addEventListener('pds:workflow-updated', workflowUpdated))
onBeforeUnmount(() => window.removeEventListener('pds:workflow-updated', workflowUpdated))
function changedRange(job: AnalysisJob | undefined, kind: 'mri' | 'ct') {
  const saved = job?.ranges?.[kind === 'mri' ? 'mri_range' : 'ct_range']
  if (!saved) return false
  try { return !sameNativeRange(saved, nativeRange(kind)) } catch { return true }
}
function nativeRange(kind: 'mri' | 'ct') { return toNativeRange(ranges[kind === 'mri' ? 'mri_start' : 'ct_start'], ranges[kind === 'mri' ? 'mri_end' : 'ct_end'], geometry(kind === 'mri' ? 't2w' : 'ct')) }
function blockedReason(phase: string) {
  if (!analysisAvailable.value) return '请先完成本次检查的全部影像核查'
  if (state.value?.problems.length) return '请先完成影像核查'
  if (!analysisAxis(geometry('t2w')) || (phase !== 'segmentation' && !analysisAxis(geometry('ct')))) return '影像空间信息尚未确认，请先完成核查'
  if (phase !== 'segmentation' && (rangeNeedsReview.mri || rangeNeedsReview.ct)) return '影像范围基准已改变，请重新看图选择范围'
  if (clinical.psa == null || clinical.ft_psa == null || !Number.isFinite(clinical.psa) || !Number.isFinite(clinical.ft_psa)) return '请填写 PSA 与 f/tPSA'
  if (phase !== 'segmentation' && Object.values(ranges).some(value => !Number.isInteger(value) || value < 1)) return '请填写完整的对齐范围'
  if (phase !== 'segmentation' && (ranges.mri_start > ranges.mri_end || ranges.ct_start > ranges.ct_end || ranges.mri_end > slices('t2w') || ranges.ct_end > slices('ct'))) return '请核对对齐范围'
  const index = phases.indexOf(phase), parent = state.value?.stages[phases[index - 1] || '']
  if (index > 0 && parent?.result.review_status !== 'confirmed') return '等待上一步结果确认'
  if (phase === 'prediction' && parent?.spatial_compatible !== true) return '该结果使用旧空间规则，请重新对齐并确认'
  if (phase === 'prediction' && (changedRange(state.value?.stages.alignment, 'mri') || changedRange(state.value?.stages.alignment, 'ct'))) return '对齐范围已改变，请重新对齐并确认'
  const model = state.value?.model_stages.find(stage => stage.id === phase)?.options.find(option => option.id === models[phase])
  if (!model?.ready) return model?.problems.join('；') || '模型尚未就绪'
  return ''
}
function canRun(phase: string) { return !locked.value && !blockedReason(phase) }
async function viewInput(kind: string) {
  previewLoading.value = kind
  try {
    const { items } = await imagingApi.series(eid)
    const row = items.find(item => item.id === state.value?.selected_series[kind])
    if (row) preview.value?.open([row], kind === 'ct' ? { start: ranges.ct_start, end: ranges.ct_end } : { start: ranges.mri_start, end: ranges.mri_end })
    else ElMessage.info('请先完成该影像的核查')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { previewLoading.value = '' }
}
function useRange(value: { seriesId: number; start: number; end: number; gridId: string }) {
  if (locked.value) return
  const kind = value.seriesId === state.value?.selected_series.ct ? 'ct' : value.seriesId === state.value?.selected_series.t2w ? 't2w' : undefined
  if (!kind || value.gridId !== geometry(kind)?.grid_id) { ElMessage.warning('影像已更新，请重新打开影像选择范围'); return }
  if (value.seriesId === state.value?.selected_series.ct) { ranges.ct_start = value.start; ranges.ct_end = value.end }
  else { ranges.mri_start = value.start; ranges.mri_end = value.end }
  rangeNeedsReview[value.seriesId === state.value?.selected_series.ct ? 'ct' : 'mri'] = false
}
async function run(phase: string) {
  if (!canRun(phase)) return
  if (state.value?.stages[phase]) {
    const message = phase === 'prediction' ? '将生成新的风险评估结果，历史结果保留。' : '将生成新版本，需基于新结果重新执行后续步骤。历史结果保留。'
    try { await ElMessageBox.confirm(message, '重新执行', { type: 'warning' }) } catch { return }
  }
  busy.value = true; submittingPhase.value = phase
  try {
    const job = await workflowApi.action<AnalysisJob>(eid, 'analysis/stages', { phase, provider_id: models[phase], ...(['segmentation', 'prediction'].includes(phase) ? { clinical } : {}), ...(phase === 'alignment' ? { mri_range: nativeRange('mri'), ct_range: nativeRange('ct') } : {}) })
    if (state.value) state.value.stages[phase] = job
    viewJob.value = undefined; void header.value?.refresh(); ElMessage.success('任务已提交')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { busy.value = false; submittingPhase.value = '' }
}
async function confirmResult(job: AnalysisJob) {
  if (locked.value || job.status !== 'succeeded' || !needsConfirmation(job)) return
  try {
    await ElMessageBox.confirm('请确认你已核对该阶段的影像和掩膜。确认后可进入下一步。', '确认分析结果', {
      confirmButtonText: '确认结果', cancelButtonText: '取消', type: 'warning',
    })
  } catch { return }
  if (locked.value || state.value?.stages[phaseOf(job)]?.id !== job.id) return
  busy.value = true
  confirmingJob.value = job.id
  try {
    await workflowApi.confirm(job.id, job.result.revision?.id)
    await header.value?.refresh()
    ElMessage.success('此阶段结果已确认')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { busy.value = false; confirmingJob.value = undefined }
}
async function cancel(job: AnalysisJob) { if (recordReadonly.value) return; try { await workflowApi.cancel(job.id); await header.value?.refresh() } catch (error) { ElMessage.error((error as Error).message) } }
function openWorkspace(job: AnalysisJob, requestedMode = previewMode.value) {
  const current = Object.values(state.value?.stages || {}).some(item => item.id === job.id)
  const mode = current && requestedMode === 'review' ? (phaseOf(job) === 'prediction' ? 'view' : 'review') : 'history'
  void router.push({ path: route.path.replace(/\/analysis$/, '/reading'), query: { jobId: String(job.id), mode, returnTo: route.fullPath } })
}
function openResult(job: AnalysisJob, mode: 'review' | 'history' = 'review') {
  if (mode === 'review' && (phaseOf(job) === 'segmentation' || phaseOf(job) === 'alignment')) {
    openWorkspace(job, mode)
    return
  }
  previewMode.value = mode
  viewJob.value = job
}
async function refreshCleanup() { try { pendingCleanup.value = (await workflowApi.pendingDeletions(eid)).pending } catch { /* Keep normal workflow polling usable if cleanup status is temporarily unavailable. */ } }
async function planDelete(job?: AnalysisJob) {
  if (locked.value || deletionLoading.value) return
  const ids = job ? [job.id] : selectedJobIds.value
  if (!ids.length) return
  deletionLoading.value = ids[0]
  try { deletion.value = await workflowApi.batchDeletionPlan(eid, ids) }
  catch (error) { ElMessage.error((error as Error).message) }
  finally { deletionLoading.value = undefined }
}
async function deleteRecords() {
  const plan = deletion.value
  if (!plan || plan.blocked || locked.value || deleting.value) return
  deleting.value = true; busy.value = true
  try {
    const result = await workflowApi.batchDelete(eid, plan.job_ids || [plan.job_id], plan.revision)
    notifyStatisticsUpdated()
    if (viewJob.value && result.job_ids.includes(viewJob.value.id)) viewJob.value = undefined
    deletion.value = undefined; selectedJobIds.value = []; historyTable.value?.clearSelection()
    await header.value?.refresh(); await refreshCleanup()
    if (result.cleanup_pending.length) ElMessage.warning('分析记录已删除，部分文件暂被占用，可稍后重试清理')
    else ElMessage.success(plan.resets_report ? '分析记录已删除，报告和检出结论已重置' : '分析记录及关联报告、结果文件已删除')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { deleting.value = false; busy.value = false }
}
async function retryCleanup() {
  if (recordReadonly.value || cleaning.value) return
  cleaning.value = true
  try { const result = await workflowApi.retryCleanup(eid); await refreshCleanup(); result.cleanup_pending.length ? ElMessage.warning('部分文件仍被占用，请稍后重试') : ElMessage.success('结果文件已清理') }
  catch (error) { ElMessage.error((error as Error).message) }
  finally { cleaning.value = false }
}
</script>

<template>
  <WorkflowHeader ref="header" current="analysis" @loaded="loaded" />
  <template v-if="state">
    <section v-if="!analysisAvailable" class="content-panel review-required" role="status"><div><h2>请先完成全部影像核查</h2><p>影像导入、转换与核查完成后，才能继续分析。</p></div><ElButton type="primary" @click="router.push(route.path.replace(/\/analysis$/, ''))">返回影像核查</ElButton></section>
    <template v-else>
    <section class="content-panel input-panel">
      <div class="section-heading"><div><h2>分析资料</h2><p>分割使用完整 T2WI；对齐范围按从头到脚层序填写，与阅片器显示一致。</p></div><ElTag :type="state.problems.length ? 'info' : 'success'" effect="plain">{{ state.problems.length ? '待核查' : '影像已就绪' }}</ElTag></div>
      <div class="input-grid">
        <ElForm label-position="top" :disabled="locked" class="clinical-fields"><ElFormItem label="PSA（ng/mL）"><ElInputNumber v-model="clinical.psa" :min="0" placeholder="填写 PSA" controls-position="right" /></ElFormItem><ElFormItem label="f/tPSA（游离 / 总 PSA）"><ElInputNumber v-model="clinical.ft_psa" :min="0" :max="1" :step=".01" placeholder="0–1" controls-position="right" /></ElFormItem></ElForm>
        <div class="range-card"><div class="range-heading"><strong>MRI 对齐范围</strong><ElButton link type="primary" :icon="View" :disabled="!state.selected_series.t2w || locked" :loading="previewLoading === 't2w'" @click="viewInput('t2w')">看图选择</ElButton></div><div class="range-inputs"><ElInputNumber v-model="ranges.mri_start" :min="1" :max="slices('t2w')" :disabled="locked" controls-position="right" aria-label="MRI 起始层序（从头到脚）" /><span>至</span><ElInputNumber v-model="ranges.mri_end" :min="ranges.mri_start" :max="slices('t2w')" :disabled="locked" controls-position="right" aria-label="MRI 结束层序（从头到脚）" /></div><p>从头到脚层序 1–{{ slices('t2w') }} · 仅用于对齐</p></div>
        <div class="range-card"><div class="range-heading"><strong>CT 对齐范围</strong><ElButton link type="primary" :icon="View" :disabled="!state.selected_series.ct || locked" :loading="previewLoading === 'ct'" @click="viewInput('ct')">看图选择</ElButton></div><div class="range-inputs"><ElInputNumber v-model="ranges.ct_start" :min="1" :max="slices('ct')" :disabled="locked" controls-position="right" aria-label="CT 起始层序（从头到脚）" /><span>至</span><ElInputNumber v-model="ranges.ct_end" :min="ranges.ct_start" :max="slices('ct')" :disabled="locked" controls-position="right" aria-label="CT 结束层序（从头到脚）" /></div><p>从头到脚层序 1–{{ slices('ct') }} · 含首尾层</p></div>
      </div>
    </section>
    <div class="analysis-heading"><div><h2>影像分析</h2><p>分割与对齐结果确认后可进入下一步，风险评估完成后可直接查看。</p></div><span>三步完成</span></div>
    <div class="stage-grid">
      <section v-for="(stage, index) in state.model_stages" :key="stage.id" class="stage content-panel" :class="{ current: state.stages[stage.id]?.status === 'running', complete: complete(state.stages[stage.id]) }">
        <div class="stage-heading"><div class="stage-title"><span class="stage-number">{{ index + 1 }}</span><h3>{{ names[stage.id] || stage.name }}</h3></div><ElTag :type="statusType(state.stages[stage.id])" size="small">{{ statusText(state.stages[stage.id]) }}</ElTag></div>
        <p class="stage-description">{{ descriptions[stage.id] }}</p>
        <label class="model-label" :for="'model-' + stage.id">{{ stage.id === 'segmentation' ? '分割模型' : stage.id === 'alignment' ? '跨模态对齐' : '风险预测' }}</label>
        <ElSelect :id="'model-' + stage.id" v-model="models[stage.id]" :disabled="locked" :aria-label="names[stage.id]"><ElOption v-for="option in stage.options" :key="option.id" :value="option.id" :label="option.name + ' · v' + option.version" :disabled="!option.ready" /></ElSelect>
        <div class="stage-state">
          <template v-if="['queued', 'running'].includes(state.stages[stage.id]?.status || '')">
            <p>{{ state.stages[stage.id]?.stage }}</p>
            <div class="task-pulse" role="status" aria-label="任务正在执行，当前阶段没有可用的百分比"><i /></div>
          </template>
          <ElAlert v-else-if="state.stages[stage.id]?.error" :title="state.stages[stage.id]!.error" type="error" :closable="false" />
          <p v-else-if="state.stage_states?.[stage.id]?.reason && state.stage_states[stage.id]?.status !== 'not_started'" class="state-hint">{{ state.stage_states[stage.id]?.reason }}</p>
          <p v-else-if="stage.id === 'prediction' && state.stages[stage.id]?.status === 'succeeded'">评估结果已生成</p>
          <p v-else-if="blockedReason(stage.id)" class="state-hint">{{ blockedReason(stage.id) }}</p>
          <p v-else>{{ state.stages[stage.id]?.result.review_status === 'confirmed' ? '结果已确认' : state.stages[stage.id]?.status === 'succeeded' ? '结果已生成，等待核对' : '资料就绪，可以开始' }}</p>
        </div>
        <div v-if="state.stages[stage.id]" class="execution-info">
          <span>{{ device(state.stages[stage.id]) }}</span><span>{{ elapsed(state.stages[stage.id]) }}</span>
          <details v-if="state.stages[stage.id]?.execution?.stages?.length" class="stage-timing">
            <summary>分阶段耗时</summary>
            <ul :aria-label="`${names[stage.id]}分阶段耗时`">
              <li v-for="(item, n) in state.stages[stage.id]?.execution?.stages" :key="n">
                <span>{{ item.stage }}</span><time :datetime="`PT${item.seconds}S`">{{ phaseDuration(item.seconds) }}</time>
              </li>
            </ul>
          </details>
        </div>
        <div class="stage-actions">
          <ElButton v-if="['queued', 'running'].includes(state.stages[stage.id]?.status || '')" type="danger" plain
            :disabled="recordReadonly" @click="cancel(state.stages[stage.id]!)">取消任务</ElButton>
          <template v-else>
            <ElButton v-if="state.stages[stage.id]?.status === 'succeeded'" type="primary" :icon="View"
              @click="openResult(state.stages[stage.id]!)">{{ needsConfirmation(state.stages[stage.id]!) ? '查看与调整' : '查看结果' }}</ElButton>
            <ElButton v-if="state.stages[stage.id]?.status === 'succeeded' && needsConfirmation(state.stages[stage.id]!)"
              type="success" plain :disabled="locked" :loading="confirmingJob === state.stages[stage.id]?.id"
              @click="confirmResult(state.stages[stage.id]!)">确认结果</ElButton>
            <ElButton :type="state.stages[stage.id]?.status === 'succeeded' ? 'default' : 'primary'"
              :disabled="!canRun(stage.id)" :loading="submittingPhase === stage.id" @click="run(stage.id)">{{ submittingPhase === stage.id ? '正在提交' : state.stages[stage.id] ? '重新执行' : verbs[stage.id] }}</ElButton>
          </template>
        </div>
      </section>
    </div>
    <PsmaHotspotsPanel :examination-id="eid" :alignment-job="state.stages.alignment" :original-series="state.selected_series" />
    </template>
    <details class="content-panel history-panel" @toggle="historyOpened = historyOpened || ($event.currentTarget as HTMLDetailsElement).open">
      <summary class="history-heading"><h2>分析记录</h2></summary>
      <div v-if="historyOpened" class="history-content">
      <div class="section-heading"><p>每次分析显示一条记录，人工修改归入该次分析，保留版本追溯。</p><ElSelect v-model="historyPhase" aria-label="筛选分析记录"><ElOption label="全部步骤" value="all" /><ElOption v-for="phase in phases" :key="phase" :label="names[phase]" :value="phase" /></ElSelect></div>
      <div class="batch-actions"><span>已选 {{ selectedJobIds.length }} 条分析记录</span><ElButton type="danger" plain :disabled="locked || !selectedJobIds.length" :loading="!!deletionLoading" @click="planDelete()">删除所选</ElButton></div><ElTable ref="historyTable" :data="history" row-key="id" @selection-change="(rows: AnalysisJob[]) => selectedJobIds = rows.map(row => row.id)" empty-text="暂无分析记录" class="history-table"><ElTableColumn type="selection" :reserve-selection="true" width="42" :selectable="() => !locked" /><ElTableColumn type="expand"><template #default="{ row }"><div class="artifact-list"><p>{{ row.job_no }}</p><p v-if="row.stale_reason" class="state-hint">{{ row.stale_reason }}</p><div v-if="phaseOf(row) === 'alignment'" class="history-ranges"><strong>对齐范围 · 从头到脚层序</strong><span>MRI {{ rangeLabel(row, 'mri') }}</span><span>CT {{ rangeLabel(row, 'ct') }}</span></div><p v-if="row.error" class="history-error">{{ row.error }}</p><a v-for="file in row.result.artifacts" :key="file.id" :href="'/api/analysis-jobs/' + row.id + '/artifacts/' + file.id" download><ElIcon><Download /></ElIcon>{{ file.filename }}</a><span v-if="!row.result.artifacts?.length">暂无结果文件</span></div></template></ElTableColumn><ElTableColumn label="分析时间" min-width="180"><template #default="{ row }">{{ dateLabel(row.created_at) }}<small v-if="row.result.edited_at" class="edited-time">修改于 {{ dateLabel(row.result.edited_at) }}</small></template></ElTableColumn><ElTableColumn label="步骤" width="130"><template #default="{ row }">{{ names[phaseOf(row)] || '分析' }}</template></ElTableColumn><ElTableColumn label="模型 / 版本" min-width="220"><template #default="{ row }">{{ modelLabel(row) }}</template></ElTableColumn><ElTableColumn label="运行耗时" min-width="145"><template #default="{ row }"><span>{{ elapsed(row) || '未记录' }}</span><small class="edited-time">{{ device(row) }}</small></template></ElTableColumn><ElTableColumn label="状态" width="100"><template #default="{ row }"><ElTag :type="statusType(row)" size="small" :title="row.stale_reason || ''">{{ statusText(row) }}</ElTag></template></ElTableColumn><ElTableColumn label="操作" width="165" fixed="right"><template #default="{ row }"><div class="history-actions"><ElButton link type="primary" :disabled="row.status !== 'succeeded'" @click="openResult(row, 'history')">查看结果</ElButton><ElButton link type="danger" :icon="Delete" :disabled="locked" :loading="deletionLoading === row.id" @click="planDelete(row)">删除</ElButton></div></template></ElTableColumn></ElTable>
      </div>
    </details>
    <div v-if="pendingCleanup.length" class="cleanup-notice"><span>{{ pendingCleanup.length }} 条已删除记录的结果文件尚待清理</span><ElButton link type="primary" :disabled="recordReadonly" :loading="cleaning" @click="retryCleanup">重试清理</ElButton></div>
    <div class="page-actions content-panel"><ElButton @click="router.push(route.path.replace(/\/analysis$/, ''))">返回影像核查</ElButton><ElButton type="primary" :icon="ArrowRight" :disabled="!state.cards[2]?.enabled" @click="router.push(route.path.replace(/\/analysis$/, '/report'))">进入诊断报告</ElButton></div>
  </template>
  <ElDialog v-model="deleteVisible" title="删除分析记录" width="min(560px, 94vw)" append-to-body :close-on-click-modal="!deleting" :close-on-press-escape="!deleting" :show-close="!deleting">
    <template v-if="deletion">
      <ElAlert v-for="reason in deletion.reasons" :key="reason" :title="reason" type="warning" :closable="false" class="deletion-warning" />
      <p v-if="deletion.already_deleted">此记录已删除。</p>
      <p v-else>将删除 {{ deletion.analysis_count || deletion.job_ids?.length || 1 }} 条分析记录（共 {{ deletion.jobs.length }} 个结果版本）及其文件，原始影像会保留。</p>
      <p v-if="deletion.jobs.length > 1">后续分析与人工调整依赖这份结果，需要一并删除。</p>
      <div class="deletion-jobs"><div v-for="job in deletion.jobs" :key="job.id"><strong>{{ names[job.phase] || '分析' }}<small>{{ job.is_selected ? '所选记录' : '关联记录' }}</small></strong><span>{{ job.job_no }}</span></div></div>
      <p v-if="deletion.reports.length">将同时删除 {{ deletion.reports.length }} 份关联报告（包含已完成的报告）。</p>
      <ElAlert v-if="deletion.resets_report" title="删除后当前报告、风险评估和检出结论将清空，相关统计同步重置。" type="warning" :closable="false" show-icon />
      <p v-if="!deletion.blocked && !deletion.already_deleted">删除后无法恢复，需重新执行相应步骤。</p>
    </template>
    <template #footer><ElButton :disabled="deleting" @click="deleteVisible = false">取消</ElButton><ElButton v-if="deletion && !deletion.blocked" type="danger" :loading="deleting" :disabled="recordReadonly || active || state?.archived" @click="deleteRecords">{{ deletion.already_deleted ? '重试清理文件' : `删除 ${deletion.analysis_count || deletion.job_ids?.length || 1} 条分析记录` }}</ElButton></template>
  </ElDialog>
  <SeriesPreviewDialog ref="preview" :examination-id="eid" @range="useRange" />
  <ElDialog v-model="resultVisible" :title="viewJob ? names[phaseOf(viewJob)] + '结果预览' : '结果预览'" width="min(1100px, 95vw)" top="4vh" append-to-body destroy-on-close><div v-if="viewJob" class="result-content"><div class="result-meta"><span>{{ viewJob.job_no }}</span><ElTag :type="statusType(viewJob)">{{ statusText(viewJob) }}</ElTag></div><div v-if="viewJob.result.prediction" class="prediction">预测恶性概率 <strong>{{ viewJob.result.prediction.probability_percent.toFixed(1) }}%</strong></div><AnalysisResultViewer :key="viewJob.id" :examination-id="eid" :job-id="viewJob.id" /></div><template #footer><ElButton @click="resultVisible = false">关闭</ElButton><ElButton v-if="viewJob" type="primary" @click="openWorkspace(viewJob)">进入阅片台</ElButton></template></ElDialog>
</template>

<style scoped>
.batch-actions{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:16px;font-size:12px;color:#7a879a}.edited-time{display:block;color:#7a879a;font-size:11px}.history-ranges{display:flex;align-items:center;flex-wrap:wrap;width:100%;gap:8px 22px;color:#5d7189;font-size:12px}.history-ranges strong{font-weight:500;color:#3e566f}
.review-required{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:16px;padding:22px}
.history-actions{display:flex;align-items:center;gap:12px;white-space:nowrap}.history-actions .el-button+.el-button{margin-left:0}.cleanup-notice{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;margin-top:12px;border:1px solid #f0dfb7;background:#fffbef;border-radius:8px;font-size:13px;color:#8a6523}.deletion-warning{margin-bottom:12px}.deletion-jobs{max-height:250px;overflow:auto;margin:14px 0;border:1px solid #e7edf3;border-radius:8px}.deletion-jobs>div{display:flex;flex-direction:column;gap:6px;padding:12px 14px}.deletion-jobs>div+div{border-top:1px solid #edf0f4}.deletion-jobs strong{display:flex;justify-content:space-between;gap:10px;font-size:14px}.deletion-jobs small{font-size:12px;font-weight:400;color:#8793a4}.deletion-jobs span{font-size:12px;color:#77869a;overflow-wrap:anywhere}

h2{font-size:18px;margin:0}h3{font-size:16px;margin:0}p{font-size:13px;color:#7a879a;line-height:1.6;margin:7px 0}.input-panel,.history-panel{padding:22px}.section-heading,.stage-heading,.range-heading,.page-actions,.result-meta,.analysis-heading{display:flex;align-items:center;justify-content:space-between;gap:16px}.input-grid{display:grid;grid-template-columns:minmax(180px,.8fr) repeat(2,minmax(220px,1fr));gap:18px;margin-top:20px;align-items:start}.clinical-fields{display:grid;gap:0}.clinical-fields .el-form-item{margin-bottom:12px}.clinical-fields .el-input-number{width:100%}.range-card{background:#f7f9fc;border:1px solid #e8edf4;border-radius:8px;padding:16px}.range-heading{margin-bottom:15px;font-size:14px}.range-inputs{display:flex;align-items:center;gap:10px}.range-inputs .el-input-number{width:130px;min-width:0;flex:1}.range-inputs span{font-size:13px;color:#7a879a}.range-card p{font-size:12px;margin:12px 0 0}.analysis-heading{margin:26px 0 14px}.analysis-heading>span{font-size:12px;color:#8a98a9}.stage-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));align-items:start;gap:16px}.stage{padding:20px;display:flex;flex-direction:column;min-width:0;border-top:3px solid #dce5ef}.stage.current{border-top-color:#2467b2}.stage.complete{border-top-color:#26927c}.stage-title{display:flex;align-items:center;gap:10px}.stage-number{display:grid;place-items:center;width:28px;height:28px;flex-shrink:0;background:#edf4fc;color:#2467b2;border-radius:50%;font-weight:600}.stage-description{min-height:40px;margin:14px 0}.model-label{font-size:12px;color:#667085;margin:0 0 7px}.stage-state{min-height:65px;padding:15px 0}.stage-state :deep(.el-alert){align-items:flex-start}.stage-state p{overflow-wrap:anywhere}.stage-actions{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:8px;border-top:1px solid #edf0f4;padding-top:16px}.stage-actions .el-button+.el-button{margin-left:0}.history-panel{margin-top:20px}.history-panel .section-heading .el-select{width:160px}.history-table{margin-top:16px}.artifact-list{padding:12px 24px;display:flex;flex-wrap:wrap;gap:10px 18px;background:#f8fafc}.artifact-list p{width:100%;margin:0}.artifact-list a{display:flex;gap:5px;align-items:center;color:#2467b2;font-size:12px;overflow-wrap:anywhere}.artifact-list span{font-size:12px;color:#8a98a9}.artifact-list .history-error{color:#b54747}.page-actions{padding:16px 22px;margin-top:18px}.result-content{max-height:calc(88dvh - 150px);overflow:auto;min-width:0}.result-meta{flex-wrap:wrap;overflow-wrap:anywhere}.prediction{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.prediction strong{margin-left:0}.result-meta{font-size:12px;color:#7a879a}.prediction{padding:20px;background:#eff6ff;border-radius:8px;margin-top:16px}.prediction strong{font-size:28px;color:#2467b2;margin-left:16px}@media(max-width:1100px){.input-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.clinical-fields{grid-column:1/-1;grid-template-columns:1fr 1fr;gap:18px}.stage-grid{grid-template-columns:1fr}.stage-description{min-height:0;margin:10px 0}.stage-state{min-height:0}.stage .el-select{max-width:500px}}@media(max-width:650px){.input-grid,.clinical-fields{grid-template-columns:1fr}.clinical-fields{gap:0}.section-heading,.analysis-heading{align-items:flex-start}.input-panel,.history-panel{padding:16px}.stage{padding:16px}.stage-title{gap:7px}.history-panel .section-heading .el-select{width:130px}.range-heading{gap:8px}}
</style>




<style scoped>
.history-heading{cursor:pointer;color:#334155}.history-heading h2{display:inline-block;margin-left:6px}.history-content{margin-top:14px}
.stage-timing{width:100%}.stage-timing summary{cursor:pointer;color:#43566f}.stage-timing ul{list-style:none;padding:0;margin:7px 0 0}.stage-timing li{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px 16px;line-height:1.6;padding:5px 0;border-bottom:1px solid #edf0f4}.stage-timing li:last-child{border-bottom:0}.stage-timing time{white-space:nowrap;font-variant-numeric:tabular-nums}
.execution-info{display:flex;flex-wrap:wrap;gap:8px 16px;font-size:12px;color:#627185;margin:10px 0}.task-pulse{height:6px;background:#e7edf4;overflow:hidden;border-radius:3px}.task-pulse i{display:block;width:25%;height:100%;background:#477aa9;animation:task-moving 1.6s ease-in-out infinite}@keyframes task-moving{from{transform:translateX(-100%)}to{transform:translateX(400%)}}@media(prefers-reduced-motion:reduce){.task-pulse i{animation:none}}
</style>
