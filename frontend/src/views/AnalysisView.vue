<script setup lang="ts">
import { computed, reactive, ref, onMounted, onBeforeUnmount } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { View, Download, Delete, VideoPlay } from '@element-plus/icons-vue'
import { recordEditingState } from '../utils/recordEditing'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
import WorkflowHeader from '../components/WorkflowHeader.vue'
import AnalysisResultViewer from '../components/AnalysisResultViewer.vue'
import AnalysisReportPanel from '../components/AnalysisReportPanel.vue'
import PsmaHotspotsPanel from '../components/PsmaHotspotsPanel.vue'
import { workflowApi, canEnterAnalysis, isOneClickActive, type Workflow, type AnalysisClinical, type AnalysisJob, type AnalysisDeletionPlan, type MappedMaskRange, type OneClickRun } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'

const clock = ref(Date.now()), submittingPhase = ref('')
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
const models = reactive<Record<string, string>>({})
const savedClinical = ref<AnalysisClinical>({ age: null, psa: null, ft_psa: null })
// Keep the typed text until save so "0." and "0.0" survive renders and workflow polling.
const clinical = reactive({ age: savedClinical.value.age, psa: savedClinical.value.psa, ft_psa: '' })
const savingClinical = ref(false)
const ftPsaValue = computed(() => {
  const text = clinical.ft_psa.trim()
  if (!text) return null
  const parts = /^(\d*)(?:\.(\d*))?(?:[eE]([+-]?\d+))?$/.exec(text)
  if (!parts || !(parts[1] || parts[2])) return undefined
  const digits = parts[1] + (parts[2] ?? '')
  const firstNonzero = digits.search(/[1-9]/)
  if (firstNonzero >= 0) {
    // Compare with one before any floating-point rounding, even for legacy exponent notation.
    const order = parts[1].length - firstNonzero - 1 + Number(parts[3] ?? 0)
    if (order > 0 || (order === 0 && !/^10*$/.test(digits.slice(firstNonzero)))) return undefined
  }
  const numeric = Number(text)
  return String(numeric) === text ? numeric : text
})
const clinicalChanges = computed(() => {
  const changes: Partial<AnalysisClinical> = {}
  for (const key of ['age', 'psa'] as const) {
    if (clinical[key] !== savedClinical.value[key]) changes[key] = clinical[key]
  }
  if (ftPsaValue.value !== undefined && clinical.ft_psa !== String(savedClinical.value.ft_psa ?? '')) {
    changes.ft_psa = ftPsaValue.value
  }
  return changes
})
const clinicalDirty = computed(() => ftPsaValue.value === undefined || Object.keys(clinicalChanges.value).length > 0)
const phases = ['segmentation', 'alignment', 'prediction']
const names: Record<string, string> = { segmentation: '前列腺分割', alignment: '跨模态对齐', prediction: '风险评估' }
const modelLabels: Record<string, string> = { segmentation: '分割模型', alignment: '对齐方法', prediction: '风险预测模型' }
const descriptions: Record<string, string> = {
  segmentation: '分割 MRI 全腺及分区，分割 CT 前列腺并计算三维质心。',
  alignment: '按三维质心对齐。修改后的 MRI 掩膜可重新映射到具备有效空间关系的 CT、PET、DWI 和 ADC。',
  prediction: '结合 PET 影像特征和已填写的临床资料，生成风险评估及报告草稿。',
}
const flowStages = computed(() => (state.value?.model_stages || [])
  .filter(stage => phases.includes(stage.id))
  .sort((a, b) => phases.indexOf(a.id) - phases.indexOf(b.id)))
const hotspotsComplete = ref(false)
const completedCount = computed(() => phases.filter(phase => complete(state.value?.stages[phase])).length + Number(hotspotsComplete.value))
const verbs: Record<string, string> = { segmentation: '开始分割', alignment: '开始对齐', prediction: '开始评估' }
const automatic = computed(() => isOneClickActive(state.value?.one_click))
const active = computed(() => automatic.value || Object.values(state.value?.stages || {}).some(job => ['queued', 'running'].includes(job.status)))
const locked = computed(() => recordReadonly.value || !analysisAvailable.value || active.value || state.value?.archived || busy.value || savingClinical.value)
const oneClickPhases: Record<OneClickRun['phase'], string> = {
  segmentation: '前列腺分割', alignment: '质心对齐', prediction: '风险评估',
  hotspots: '生成 PSMA 热图', targets: '定位靶点', report: '生成报告草稿',
}
const oneClickPending = computed(() => submittingPhase.value === 'one-click' || automatic.value)
const modelSelectionReady = computed(() => phases.every(phase => {
  const stage = state.value?.model_stages.find(item => item.id === phase)
  return stage?.options.some(option => option.id === models[phase] && option.ready)
}))
const segmentationCentroid = computed(() => {
  const job = state.value?.stages.segmentation
  return job?.status === 'succeeded' ? centroidLabel(job.result.mri_localization?.centroid_lps_mm) : ''
})
const segmentationCoverage = computed(() => {
  const job = state.value?.stages.segmentation
  const range = job?.result.mri_localization?.head_to_foot_range
  return complete(job) && range?.index_base === 1 && range.order === 'head_to_foot' ? mappedCoverageLabel(range) : ''
})
const alignmentCoverage = computed(() => mappedCoverage(state.value?.stages.alignment))
const alignmentPetWarning = computed(() => petAlignmentWarning(state.value?.stages.alignment))
const previewMode = ref<'review' | 'history'>('review')
const viewJob = ref<AnalysisJob>(), historyPhase = ref('all')
const deletion = ref<AnalysisDeletionPlan>(), deleting = ref(false), deletionLoading = ref<number>()
const historyTable = ref<{ clearSelection(): void }>()
const historyOpened = ref(false)
const selectedJobIds = ref<number[]>([])
const pendingCleanup = ref<{id:number;job_no:string}[]>([]), cleaning = ref(false)
const deleteVisible = computed({ get: () => !!deletion.value, set: value => { if (!value && !deleting.value) deletion.value = undefined } })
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
function complete(job?: AnalysisJob) {
  return job?.status === 'succeeded'
}
const statusText = (job?: AnalysisJob) => job?.is_current === false ? '旧版本' : !job ? '未开始' : ({ queued: '排队中', running: '执行中', succeeded: '已完成', failed: '失败', canceled: '已取消' }[job.status] || job.status)
const statusType = (job?: AnalysisJob) => job?.is_current === false ? 'info' : job?.status === 'failed' ? 'danger' : complete(job) ? 'success' : 'info'
function phaseOf(job: AnalysisJob) { return job.phase || job.result.phase || Object.keys(job.provider_snapshot).filter(key => phases.includes(key)).sort((a, b) => phases.indexOf(b) - phases.indexOf(a))[0] || '' }
function modelLabel(job: AnalysisJob) { const phase = phaseOf(job), model = job.provider_snapshot[phase]; const option = state.value?.model_stages.find(stage => stage.id === phase)?.options.find(option => option.id === model?.id); return model ? (option?.name || model.id) + ' · V' + model.version : '—' }
function dateLabel(value?: string) { if (!value) return '—'; return new Date(value).toLocaleString('zh-CN', { hour12: false }) }
function geometry(kind: string) { return state.value?.series.find(row => row.id === state.value?.selected_series[kind])?.geometry }
function centroidLabel(point?: [number, number, number] | null) {
  if (!Array.isArray(point) || point.length !== 3 || !point.every(Number.isFinite)) return ''
  const [x, y, z] = point.map(coordinate => coordinate.toFixed(1))
  return `X ${x} / Y ${y} / Z ${z}`
}
// Earlier jobs store their original progress text alongside each measured duration.
const legacySegmentationLabels: Record<string, string> = {
  '加载分割运行环境与模型': 'MRI 分割：加载运行环境与模型',
  '分割模型已就绪': 'MRI 分割：模型已就绪',
  '准备完整 T2WI': 'MRI 全腺：准备 T2WI',
  '加载前列腺分割模型': 'MRI 全腺：加载模型',
  '生成前列腺分区输入': 'MRI 分区：生成分区输入',
  '加载分区模型': 'MRI 分区：加载模型',
  '分割后处理与空间恢复': 'MRI 分割：后处理与空间恢复',
  '恢复标准影像网格并保存分割结果': 'MRI 分割：恢复标准网格并保存掩膜',
  '校验分割输出': 'MRI 分割：校验分割结果',
  'CT 前列腺自动定位': 'CT 前列腺分割',
  '定位 CT 前列腺起始层': 'CT 全腺：准备分割输入',
  'CT701：读取 CT 影像': 'CT 全腺：读取 CT 影像',
  'CT701：加载模型权重': 'CT 全腺：加载模型',
  'CT701：准备推理体积': 'CT 全腺：准备模型输入',
  'CT701：将定位掩膜恢复到原网格': 'CT 全腺：恢复掩膜至原网格',
  'CT701：计算前列腺起始层与质心': 'CT 全腺：计算三维质心',
  'CT701：保存定位参考掩膜': 'CT 全腺：保存分割掩膜',
  '校验 CT 前列腺定位结果': 'CT 全腺：校验分割结果',
}
function progressLabel(phase: string, label?: string) {
  if (phase !== 'segmentation' || !label) return label
  return legacySegmentationLabels[label] ?? label.replace(/^完整前列腺：/, 'MRI 全腺：')
    .replace(/^前列腺分区：/, 'MRI 分区：').replace(/^CT701：/, 'CT 全腺：')
}
function mappedCoverageLabel(range?: MappedMaskRange) {
  if (!range || !Number.isInteger(range.start) || !Number.isInteger(range.end) || range.start < 1 || range.end < range.start) return ''
  const layers = range.end === range.start ? `${range.start}` : `${range.start}–${range.end}`
  return `第 ${layers} 层（共 ${range.end - range.start + 1} 层）`
}
function mappedCoverage(job?: AnalysisJob) {
  const ranges = job?.status === 'succeeded' ? job.result.mapped_mask_ranges : undefined
  return (['ct', 'pet', 'dwi', 'adc'] as const)
    .map(kind => ({ modality: kind.toUpperCase(), label: mappedCoverageLabel(ranges?.[kind]) }))
    .filter(item => item.label)
}
function petAlignmentWarning(job?: AnalysisJob) {
  if (job?.status !== 'succeeded') return ''
  const { pet_alignment_status: status, pet_alignment_reason: reason } = job.result
  if (status === 'reference_unverified') return reason || 'CT 与 PET 的空间关系尚未核验。'
  if (status === 'mask_outside_fov') return reason || '映射后的前列腺掩膜位于 PET 视野外。'
  return ''
}
function rangeLabel(job: AnalysisJob, kind: 'mri' | 'ct') {
  const native = job.ranges?.[kind === 'mri' ? 'mri_range' : 'ct_range'], recorded = native?.head_to_foot_range
  if (recorded?.index_base === 1 && recorded.order === 'head_to_foot' && Number.isInteger(recorded.start)
    && Number.isInteger(recorded.end) && recorded.start >= 1 && recorded.end >= recorded.start) return `${recorded.start}–${recorded.end}`
  if (native && Number.isInteger(native.start) && Number.isInteger(native.end) && native.start >= 0 && native.end >= native.start)
    return `${native.start}–${native.end}（原始索引，从 0 开始）`
  return '未记录'
}
function acceptClinical(value: Workflow['clinical']) {
  const next = { age: value.age ?? null, psa: value.psa ?? null, ft_psa: value.ft_psa ?? null }
  Object.assign(clinical, next, { ft_psa: String(next.ft_psa ?? '') })
  savedClinical.value = next
}

function clinicalNumber(value: string): number | null {
  return value === '' ? null : Number(value)
}

async function saveClinical() {
  if (locked.value || !clinicalDirty.value || ftPsaValue.value === undefined) return
  savingClinical.value = true
  try {
    const saved = await workflowApi.saveClinical(eid, clinicalChanges.value)
    acceptClinical(saved.clinical)
    await header.value?.refresh()
    ElMessage.success('资料已保存')
  } catch (error) {
    ElMessage.error((error as Error).message)
  } finally {
    savingClinical.value = false
  }
}

async function startOneClick() {
  if (locked.value || !state.value || !modelSelectionReady.value || ftPsaValue.value === undefined) return
  busy.value = true
  submittingPhase.value = 'one-click'
  try {
    if (clinicalDirty.value) {
      const updated = await workflowApi.saveClinical(eid, clinicalChanges.value)
      acceptClinical(updated.clinical)
    }
    const run = await workflowApi.action<OneClickRun>(eid, 'analysis/one-click', {
      segmentation: models.segmentation, alignment: models.alignment, prediction: models.prediction,
    })
    state.value.one_click = run
    if (run.status === 'succeeded') ElMessage.success('本次检查已有完整结果，可打开诊断报告')
    else if (isOneClickActive(run)) ElMessage.success('一键分析已提交，可离开页面后再查看进度')
  } catch (error) {
    ElMessage.error((error as Error).message)
  } finally {
    await header.value?.refresh()
    submittingPhase.value = ''
    busy.value = false
  }
}

function openReport() {
  void router.push(route.path.replace(/\/analysis$/, '/report'))
}

onBeforeRouteLeave(async () => {
  if (savingClinical.value) {
    ElMessage.info('正在保存资料，请稍候')
    return false
  }
  if (!clinicalDirty.value) return true
  try {
    await ElMessageBox.confirm('资料有未保存的修改，离开后将丢失这些修改。', '离开影像分析', {
      confirmButtonText: '放弃修改并离开', cancelButtonText: '继续填写', type: 'warning',
    })
    return true
  } catch { return false }
})

function loaded(value: Workflow) {
  if (!value.model_stages.length && state.value) value = { ...value, model_stages: state.value.model_stages }
  state.value = value
  selectedJobIds.value = selectedJobIds.value.filter(id => value.jobs.some(job => job.id === id))
  for (const stage of value.model_stages) {
    if (stage.options.some(option => option.id === models[stage.id])) continue
    const previous = stage.id === 'alignment' ? undefined : value.stages[stage.id]?.provider_snapshot[stage.id]?.id
    models[stage.id] = previous && stage.options.some(option => option.id === previous) ? previous : stage.default_id
  }
  if (!clinicalDirty.value && !savingClinical.value) acceptClinical(value.clinical)
  void refreshCleanup()
}
function workflowUpdated(event: Event) {
  const detail = (event as CustomEvent<{ examinationId: number; workflow: Workflow }>).detail
  if (detail?.examinationId === eid) loaded(detail.workflow)
}
onMounted(() => window.addEventListener('pds:workflow-updated', workflowUpdated))
onBeforeUnmount(() => window.removeEventListener('pds:workflow-updated', workflowUpdated))
function blockedReason(phase: string) {
  if (!analysisAvailable.value) return '请先完成本次检查的全部影像核查'
  if (state.value?.problems.length) return '请先完成影像核查'
  if (!geometry('t2w')?.spatial_verified || !geometry('ct')?.spatial_verified) return '影像空间信息尚未确认，请先完成核查'
  const index = phases.indexOf(phase), parent = state.value?.stages[phases[index - 1] || '']
  if (index > 0 && parent?.status !== 'succeeded') return '等待上一步完成'
  if (phase === 'prediction' && parent?.spatial_compatible !== true) return '该结果使用旧空间规则，请重新对齐'
  if (phase === 'prediction' && petAlignmentWarning(parent)) return 'PET 掩膜尚未映射，请核对对齐结果'
  if (phase === 'prediction' && clinicalDirty.value) return '请先保存已修改的资料'
  const model = state.value?.model_stages.find(stage => stage.id === phase)?.options.find(option => option.id === models[phase])
  if (!model?.ready) return model?.problems.join('；') || '模型尚未就绪'
  return ''
}
function canRun(phase: string) { return !locked.value && !blockedReason(phase) }
async function run(phase: string) {
  if (!canRun(phase)) return
  if (state.value?.stages[phase]) {
    const message = phase === 'prediction' ? '将生成新的风险评估结果，历史结果保留。' : '将生成新版本，需基于新结果重新执行后续步骤。历史结果保留。'
    try { await ElMessageBox.confirm(message, '重新执行', { type: 'warning' }) } catch { return }
    if (!canRun(phase)) return
  }
  busy.value = true; submittingPhase.value = phase
  try {
    const job = await workflowApi.action<AnalysisJob>(eid, 'analysis/stages', {
      phase,
      provider_id: models[phase],
    })
    if (state.value) state.value.stages[phase] = job
    viewJob.value = undefined; void header.value?.refresh(); ElMessage.success('任务已提交')
  } catch (error) { ElMessage.error((error as Error).message) }
  finally { busy.value = false; submittingPhase.value = '' }
}
async function cancel(job: AnalysisJob) { if (recordReadonly.value) return; try { await workflowApi.cancel(job.id); await header.value?.refresh() } catch (error) { ElMessage.error((error as Error).message) } }
function openWorkspace(job: AnalysisJob, requestedMode = previewMode.value) {
  const current = Object.values(state.value?.stages || {}).some(item => item.id === job.id)
  const phase = phaseOf(job)
  const mode = current && requestedMode === 'review' ? (phase === 'prediction' ? 'view' : 'review') : 'history'
  void router.push({ path: route.path.replace(/\/analysis$/, '/reading'), query: {
    jobId: String(job.id), mode, returnTo: route.fullPath, ...(phase === 'segmentation' ? { kinds: 't2w' } : {}),
  } })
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
  <div class="analysis-workspace">
  <WorkflowHeader ref="header" current="analysis" @loaded="loaded" />
  <template v-if="state">
    <section v-if="!analysisAvailable" class="content-panel review-required" role="status"><div><h2>请先完成全部影像核查</h2><p>影像导入、转换与核查完成后，才能继续分析。</p></div><ElButton type="primary" @click="router.push(route.path.replace(/\/analysis$/, ''))">返回影像核查</ElButton></section>
    <template v-else>
      <section class="content-panel clinical-panel" aria-labelledby="clinical-heading">
        <div class="clinical-heading"><h2 id="clinical-heading">资料填写</h2><span>选填</span></div>
        <ElForm :disabled="locked" class="clinical-form" @submit.prevent="saveClinical">
          <ElFormItem label="年龄（岁）">
            <ElInput :model-value="clinical.age ?? ''" type="number" inputmode="numeric" min="0" max="130" step="1" placeholder="未填写"
              @update:model-value="clinical.age = clinicalNumber($event)" />
          </ElFormItem>
          <ElFormItem label="PSA（ng/mL）">
            <ElInput :model-value="clinical.psa ?? ''" type="number" inputmode="decimal" min="0" step="any" placeholder="未填写"
              @update:model-value="clinical.psa = clinicalNumber($event)" />
          </ElFormItem>
          <ElFormItem label="f/tPSA（0–1）" title="游离 PSA / 总 PSA">
            <ElInput v-model="clinical.ft_psa" inputmode="decimal" placeholder="例如 0.16"
              :aria-invalid="ftPsaValue === undefined" :aria-describedby="ftPsaValue === undefined ? 'ft-psa-error' : undefined" />
          </ElFormItem>
          <div class="clinical-actions">
            <ElButton type="primary" plain native-type="submit" :disabled="locked || !clinicalDirty || ftPsaValue === undefined" :loading="savingClinical">保存资料</ElButton>
            <p v-if="ftPsaValue === undefined" id="ft-psa-error" role="alert">f/tPSA 请输入 0 到 1 之间的数值，例如 0.16。</p>
            <p v-else-if="clinicalDirty" role="status">资料有未保存的修改。</p>
          </div>
        </ElForm>
      </section>
      <div class="analysis-columns">
      <section class="content-panel analysis-flow" aria-labelledby="imaging-analysis-heading">
        <header class="flow-heading">
          <h2 id="imaging-analysis-heading">分析流程</h2>
          <div class="flow-header-actions">
            <span class="flow-progress">{{ completedCount }} / 4 项已完成</span>
            <ElButton type="primary" :icon="VideoPlay" :loading="oneClickPending" :disabled="locked || !modelSelectionReady || ftPsaValue === undefined || !!state.one_click_blocker"
              @click="startOneClick">{{ oneClickPending ? '一键分析进行中' : '一键分析并生成报告' }}</ElButton>
          </div>
        </header>
        <p v-if="automatic && state.one_click" class="run-status" role="status">
          {{ state.one_click.status === 'queued' ? '已排队' : '正在执行' }} · {{ oneClickPhases[state.one_click.phase] }}
        </p>
        <ElAlert v-else-if="state.one_click_blocker" class="run-failure" type="warning" show-icon :closable="false"
          title="暂时无法一键分析" :description="state.one_click_blocker" />
        <ElAlert v-else-if="state.one_click?.status === 'failed'" class="run-failure" type="error" show-icon :closable="false"
          :title="'一键分析未完成 · ' + oneClickPhases[state.one_click.phase]" :description="state.one_click.error || '可再次点击一键分析继续。'" />
        <div class="stage-grid">
          <section v-for="stage in flowStages" :key="stage.id" class="flow-card"
            :class="{ 'is-active': ['queued','running'].includes(state.stages[stage.id]?.status || ''), 'is-complete': complete(state.stages[stage.id]), 'is-failed': state.stages[stage.id]?.status === 'failed' }">
            <div class="flow-card-heading">
              <span class="flow-number">0{{ phases.indexOf(stage.id) + 1 }}</span>
              <h3 class="flow-card-title">{{ stage.id === 'alignment' ? '质心对齐' : names[stage.id] }}</h3>
              <span class="flow-status">{{ state.stages[stage.id] ? statusText(state.stages[stage.id]) : '待运行' }}</span>
              <p class="flow-description">{{ descriptions[stage.id] }}</p>
            </div>
            <div class="model-field">
              <label :for="'model-' + stage.id">{{ modelLabels[stage.id] }}</label>
              <ElSelect :id="'model-' + stage.id" v-model="models[stage.id]" :disabled="locked" :aria-label="modelLabels[stage.id]">
                <ElOption v-for="option in stage.options" :key="option.id" :value="option.id" :label="option.name + ' · V' + option.version" :disabled="!option.ready" />
              </ElSelect>
            </div>
            <div class="stage-state">
              <p v-if="['queued', 'running'].includes(state.stages[stage.id]?.status || '')" role="status">{{ progressLabel(stage.id, state.stages[stage.id]?.stage) }}</p>
              <ElAlert v-else-if="state.stages[stage.id]?.error" :title="state.stages[stage.id]!.error" type="error" :closable="false" />
              <p v-else-if="state.stage_states?.[stage.id]?.reason && state.stage_states[stage.id]?.status !== 'not_started'" class="state-hint">{{ state.stage_states[stage.id]?.reason }}</p>
              <p v-else-if="stage.id === 'prediction' && state.stages[stage.id]?.status === 'succeeded'">评估结果已生成</p>
              <p v-else-if="blockedReason(stage.id)" class="state-hint">{{ blockedReason(stage.id) }}</p>
              <div v-if="stage.id === 'segmentation' && (segmentationCoverage || segmentationCentroid)" class="stage-results">
                <div v-if="segmentationCoverage" class="result-line"><strong>MRI 全腺覆盖</strong><span class="range-chip">{{ segmentationCoverage }}</span></div>
                <div v-if="segmentationCentroid" class="result-line"><strong>MRI 质心（LPS，mm）</strong><span>{{ segmentationCentroid }}</span></div>
              </div>
              <template v-if="stage.id === 'alignment'">
                <div v-if="alignmentCoverage.length" class="stage-results">
                  <strong>映射掩膜覆盖</strong>
                  <div class="range-list"><span v-for="{ modality, label } in alignmentCoverage" :key="modality" class="range-chip">{{ modality }} {{ label }}</span></div>
                </div>
                <ElAlert v-if="alignmentPetWarning" title="PET 掩膜未生成" :description="alignmentPetWarning" type="warning" :closable="false" />
              </template>
            </div>
            <div class="flow-card-footer">
              <div v-if="state.stages[stage.id]" class="execution-info">
                <span class="device-name">{{ device(state.stages[stage.id]) }}</span><span>{{ elapsed(state.stages[stage.id]) }}</span>
                <details v-if="state.stages[stage.id]?.execution?.stages?.length" class="stage-timing">
                  <summary>分阶段耗时</summary>
                  <ul :aria-label="`${names[stage.id]}分阶段耗时`">
                    <li v-for="(item, n) in state.stages[stage.id]?.execution?.stages" :key="n">
                      <span>{{ progressLabel(stage.id, item.stage) }}</span><time :datetime="`PT${item.seconds}S`">{{ phaseDuration(item.seconds) }}</time>
                    </li>
                  </ul>
                </details>
              </div>
              <div class="stage-actions">
                <ElButton v-if="['queued', 'running'].includes(state.stages[stage.id]?.status || '')" type="danger" plain
                  :disabled="recordReadonly" @click="cancel(state.stages[stage.id]!)">取消任务</ElButton>
                <template v-else>
                  <ElButton v-if="state.stages[stage.id]?.status === 'succeeded'" type="primary" :icon="View"
                    plain @click="openResult(state.stages[stage.id]!)">{{ stage.id === 'prediction' ? '查看结果' : stage.id === 'alignment' ? '查看对齐' : '查看分割' }}</ElButton>
                  <ElButton :type="state.stages[stage.id]?.status === 'succeeded' ? 'default' : 'primary'"
                    :disabled="!canRun(stage.id)" :loading="submittingPhase === stage.id" @click="run(stage.id)">{{ submittingPhase === stage.id ? '正在提交' : state.stages[stage.id] ? '重新执行' : verbs[stage.id] }}</ElButton>
                </template>
              </div>
            </div>
          </section>
          <PsmaHotspotsPanel :examination-id="eid" :alignment-job="state.stages.alignment"
            :one-click="state.one_click" :original-series="state.selected_series" @completion-change="hotspotsComplete = $event" />
        </div>
      </section>
      <AnalysisReportPanel :workflow="state" :hotspots-ready="hotspotsComplete" @open="openReport" />
      </div>
    </template>
    <details class="content-panel history-panel" @toggle="historyOpened = historyOpened || ($event.currentTarget as HTMLDetailsElement).open">
      <summary class="history-heading"><h2>分析记录</h2></summary>
      <div v-if="historyOpened" class="history-content">
      <div class="section-heading"><p>每次分析显示一条记录，人工修改归入该次分析，保留版本追溯。</p><ElSelect v-model="historyPhase" aria-label="筛选分析记录"><ElOption label="全部步骤" value="all" /><ElOption v-for="phase in phases" :key="phase" :label="names[phase]" :value="phase" /></ElSelect></div>
      <div class="batch-actions"><span>已选 {{ selectedJobIds.length }} 条分析记录</span><ElButton type="danger" plain :disabled="locked || !selectedJobIds.length" :loading="!!deletionLoading" @click="planDelete()">删除所选</ElButton></div><ElTable ref="historyTable" :data="history" row-key="id" @selection-change="(rows: AnalysisJob[]) => selectedJobIds = rows.map(row => row.id)" empty-text="暂无分析记录" class="history-table"><ElTableColumn type="selection" :reserve-selection="true" width="42" :selectable="() => !locked" /><ElTableColumn type="expand"><template #default="{ row }"><div class="artifact-list"><p>{{ row.job_no }}</p><p v-if="row.stale_reason" class="state-hint">{{ row.stale_reason }}</p>
        <div v-if="phaseOf(row) === 'alignment' && (row.ranges?.mri_range || row.ranges?.ct_range)" class="history-ranges">
          <strong>历史手动对齐范围</strong>
          <span v-if="row.ranges?.mri_range">MRI {{ rangeLabel(row, 'mri') }}</span>
          <span v-if="row.ranges?.ct_range">CT {{ rangeLabel(row, 'ct') }}</span>
        </div>
        <div v-if="phaseOf(row) === 'alignment' && row.result.mapped_mask_ranges" class="history-ranges">
          <strong>映射掩膜覆盖范围</strong>
          <span v-for="{ modality, label } in mappedCoverage(row)" :key="modality">{{ modality }} {{ label }}</span>
        </div>
        <p v-if="phaseOf(row) === 'alignment' && petAlignmentWarning(row)">PET 掩膜未生成。{{ petAlignmentWarning(row) }}</p>
        <p v-if="row.error" class="history-error">{{ row.error }}</p><a v-for="file in row.result.artifacts" :key="file.id" :href="'/api/analysis-jobs/' + row.id + '/artifacts/' + file.id" download><ElIcon><Download /></ElIcon>{{ file.filename }}</a><span v-if="!row.result.artifacts?.length">暂无结果文件</span></div></template></ElTableColumn><ElTableColumn label="分析时间" min-width="180"><template #default="{ row }">{{ dateLabel(row.created_at) }}<small v-if="row.result.edited_at" class="edited-time">修改于 {{ dateLabel(row.result.edited_at) }}</small></template></ElTableColumn><ElTableColumn label="步骤" width="130"><template #default="{ row }">{{ names[phaseOf(row)] || '分析' }}</template></ElTableColumn><ElTableColumn label="模型 / 版本" min-width="220"><template #default="{ row }">{{ modelLabel(row) }}</template></ElTableColumn><ElTableColumn label="运行耗时" min-width="145"><template #default="{ row }"><span>{{ elapsed(row) || '未记录' }}</span><small class="edited-time">{{ device(row) }}</small></template></ElTableColumn><ElTableColumn label="状态" width="100"><template #default="{ row }"><ElTag :type="statusType(row)" size="small" :title="row.stale_reason || ''">{{ statusText(row) }}</ElTag></template></ElTableColumn><ElTableColumn label="操作" width="165" fixed="right"><template #default="{ row }"><div class="history-actions"><ElButton link type="primary" :disabled="row.status !== 'succeeded'" @click="openResult(row, 'history')">查看结果</ElButton><ElButton link type="danger" :icon="Delete" :disabled="locked" :loading="deletionLoading === row.id" @click="planDelete(row)">删除</ElButton></div></template></ElTableColumn></ElTable>
      </div>
    </details>
    <div v-if="pendingCleanup.length" class="cleanup-notice"><span>{{ pendingCleanup.length }} 条已删除记录的结果文件尚待清理</span><ElButton link type="primary" :disabled="recordReadonly" :loading="cleaning" @click="retryCleanup">重试清理</ElButton></div>
  </template>
  </div>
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
  <ElDialog v-model="resultVisible" :title="viewJob ? names[phaseOf(viewJob)] + '结果预览' : '结果预览'" width="min(1100px, 95vw)" top="4vh" append-to-body destroy-on-close><div v-if="viewJob" class="result-content"><div class="result-meta"><span>{{ viewJob.job_no }}</span><ElTag :type="statusType(viewJob)">{{ statusText(viewJob) }}</ElTag></div><div v-if="viewJob.result.prediction" class="prediction">预测恶性概率 <strong>{{ viewJob.result.prediction.probability_percent.toFixed(1) }}%</strong></div><AnalysisResultViewer :key="viewJob.id" :examination-id="eid" :job-id="viewJob.id" :modality="phaseOf(viewJob) === 'segmentation' ? 't2w' : undefined" /></div><template #footer><ElButton @click="resultVisible = false">关闭</ElButton><ElButton v-if="viewJob" type="primary" @click="openWorkspace(viewJob)">进入阅片台</ElButton></template></ElDialog>
</template>

<style scoped>
.batch-actions{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:16px;font-size:12px;color:#7a879a}.edited-time{display:block;color:#7a879a;font-size:11px}.history-ranges{display:flex;align-items:center;flex-wrap:wrap;width:100%;gap:8px 22px;color:#5d7189;font-size:12px}.history-ranges strong{font-weight:500;color:#3e566f}
.review-required{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:16px;padding:22px}
.history-actions{display:flex;align-items:center;gap:12px;white-space:nowrap}.history-actions .el-button+.el-button{margin-left:0}.cleanup-notice{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:12px 18px;margin-top:12px;border:1px solid #f0dfb7;background:#fffbef;border-radius:8px;font-size:13px;color:#8a6523}.deletion-warning{margin-bottom:12px}.deletion-jobs{max-height:250px;overflow:auto;margin:14px 0;border:1px solid #e7edf3;border-radius:8px}.deletion-jobs>div{display:flex;flex-direction:column;gap:6px;padding:12px 14px}.deletion-jobs>div+div{border-top:1px solid #edf0f4}.deletion-jobs strong{display:flex;justify-content:space-between;gap:10px;font-size:14px}.deletion-jobs small{font-size:12px;font-weight:400;color:#8793a4}.deletion-jobs span{font-size:12px;color:#77869a;overflow-wrap:anywhere}

h2{font-size:18px;margin:0}h3{font-size:16px;margin:0}p{font-size:13px;color:#7a879a;line-height:1.6;margin:7px 0}.history-panel{padding:22px}.section-heading,.result-meta{display:flex;align-items:center;justify-content:space-between;gap:16px}
.history-panel{margin-top:20px}.history-panel .section-heading .el-select{width:160px}.history-table{margin-top:16px}.artifact-list{padding:12px 24px;display:flex;flex-wrap:wrap;gap:10px 18px;background:#f8fafc}.artifact-list p{width:100%;margin:0}.artifact-list a{display:flex;gap:5px;align-items:center;color:#2467b2;font-size:12px;overflow-wrap:anywhere}.artifact-list span{font-size:12px;color:#8a98a9}.artifact-list .history-error{color:#b54747}.result-content{max-height:calc(88dvh - 150px);overflow:auto;min-width:0}.result-meta{flex-wrap:wrap;overflow-wrap:anywhere}.prediction{display:flex;flex-wrap:wrap;align-items:center;gap:8px}.prediction strong{margin-left:0}.result-meta{font-size:12px;color:#7a879a}.prediction{padding:20px;background:#eff6ff;border-radius:8px;margin-top:16px}.prediction strong{font-size:28px;color:#2467b2;margin-left:16px}@media (max-width: 650px) {
  .section-heading { align-items: flex-start; }
  .history-panel { padding: 16px; }
  .history-panel .section-heading .el-select { width: 130px; }
}
.history-heading{cursor:pointer;color:#334155}.history-heading h2{display:inline-block;margin-left:6px}.history-content{margin-top:14px}
.clinical-panel, .analysis-flow {
  color: #183952;
  border: 1px solid #cedee9;
  border-radius: 10px;
}
.analysis-workspace { container-type: inline-size; }
.analysis-columns { display: grid; grid-template-columns: minmax(0, 1fr) clamp(260px, 20%, 324px); gap: 18px; align-items: start; }
.analysis-columns > .report-preview { position: sticky; top: 16px; }
.flow-header-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 12px 18px; }
.run-status { margin-top: 14px; color: #225e95; }
.run-failure { margin-top: 14px; }
@container (max-width: 1060px) {
  .analysis-columns { grid-template-columns: minmax(0, 1fr); }
  .analysis-columns > .report-preview { position: static; }
}
.clinical-panel { padding: 20px 24px; margin-bottom: 16px; }
.clinical-heading { display: flex; align-items: baseline; gap: 8px; margin-bottom: 16px; }
.clinical-heading span { color: #5c7388; font-size: 12px; }
.clinical-form { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 32px; max-width: 740px; }
.clinical-form .el-form-item { display: grid; grid-template-columns: 8em minmax(0, 1fr); align-items: center; gap: 8px; margin: 0; }
.clinical-form :deep(.el-form-item__label) { display: block; height: auto; padding: 0; color: #486179; text-align: left; line-height: 1.5; }
.clinical-actions { grid-column: 1 / -1; display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.clinical-actions p { margin: 0; color: #92651c; }
@container (max-width: 650px) {
  .clinical-panel { padding: 16px; }
  .clinical-form { grid-template-columns: minmax(0, 1fr); }
}
@container (max-width: 380px) {
  .clinical-form .el-form-item { grid-template-columns: minmax(0, 1fr); gap: 4px; }
}
.analysis-flow { container-type: inline-size; padding: clamp(16px, 2vw, 28px); }
.flow-heading { display: flex; align-items: center; gap: 12px; justify-content: space-between; flex-wrap: wrap; }
.flow-heading h2 { font-size: 21px; }
.flow-progress { color: #48647c; font-size: 13px; font-variant-numeric: tabular-nums; }
.stage-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 20px; margin-top: 20px; }
.model-field { display: grid; grid-template-columns: 6em minmax(0, 1fr); align-items: center; gap: 10px; min-height: 42px; padding: 2px 6px 2px 14px; background: #f8fafc; border: 1px solid #dfe7ef; border-radius: 10px; font-size: 14px; }
.model-field:focus-within { outline: 2px solid #4885c0; outline-offset: 1px; }
.model-field :deep(.el-select__wrapper) { padding-left: 0; background: transparent; box-shadow: none; font-size: inherit; }
.model-field label { color: #48647c; line-height: 24px; }
.stage-results { color: #48647c; font-size: 13px; }
.stage-state p { margin: 9px 0 0; color: #536a7e; overflow-wrap: anywhere; }
.stage-state :deep(.el-alert) { margin-top: 8px; }
.stage-results { display: grid; gap: 10px; margin-top: 16px; padding: 14px; background: #f8fafc; border: 1px solid #e8eef4; border-radius: 10px; }
.result-line, .range-list { display: flex; align-items: baseline; gap: 6px 10px; flex-wrap: wrap; }
.result-line { justify-content: space-between; }
.stage-results strong { font-weight: 500; }
.range-chip { padding: 2px 7px; border-radius: 5px; border: 1px solid #bce2da; background: #f3fbf9; color: #23665d; font-variant-numeric: tabular-nums; }
@container (max-width: 720px) {
  .stage-grid { grid-template-columns: minmax(0, 1fr); }
}
@container (max-width: 380px) {
  .model-field { grid-template-columns: minmax(0, 1fr); gap: 5px; }
}
.execution-info { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; min-width: 0; color: #536b82; font-size: 12px; }
.device-name { padding: 4px 7px; border-radius: 5px; background: #f0f4f8; overflow-wrap: anywhere; }
.stage-timing summary { cursor: pointer; color: #2467a8; }
.stage-timing[open], .execution-info:has(.stage-timing[open]) { flex-basis: 100%; }
.stage-timing ul { list-style: none; padding: 0; margin: 7px 0 0; }
.stage-timing li { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px 16px; padding: 5px 0; border-bottom: 1px solid #edf0f4; }
.stage-timing li:last-child { border: 0; }
.stage-timing time { font-variant-numeric: tabular-nums; }
.stage-actions { display: flex; align-items: center; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-left: auto; }
</style>

<style>
/* The model stages and the PSMA panel share the same workflow card layout. */
.analysis-flow .flow-card {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 320px;
  box-sizing: border-box;
  padding: clamp(18px, 1.6vw, 26px);
  border: 1px solid #cbdce7;
  border-radius: 15px;
  background: #fff;
}
.analysis-flow .flow-card-heading {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  grid-template-areas: 'number title status' 'number description description';
  gap: 3px 12px;
  margin-bottom: 18px;
  align-items: start;
}
.analysis-flow .flow-card-title { grid-area: title; margin: 0; align-self: center; color: #163954; font-size: 18px; line-height: 1.4; }
.analysis-flow .flow-number {
  grid-area: number; display: grid; place-items: center; width: 34px; height: 34px; border-radius: 8px;
  border: 1px solid #d5e4f7; background: #f1f6fd; color: #245fab;
  font-size: 13px; font-weight: 700; font-variant-numeric: tabular-nums;
}
.analysis-flow .flow-status { grid-area: status; display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; color: #526d83; background: #f5f7fa; border: 1px solid #dce4eb; border-radius: 20px; font-size: 12px; }
.analysis-flow .flow-status::before { content: ''; width: 7px; height: 7px; flex: none; border-radius: 50%; background: currentColor; }
.analysis-flow .is-complete .flow-status { color: #16785e; background: #eefaf4; border-color: #b8e7ce; }
.analysis-flow .is-active .flow-status { color: #2365a3; background: #eff6ff; border-color: #c7dcf3; }
.analysis-flow .is-failed .flow-status { color: #a33e3a; background: #fff4f3; border-color: #f0cfcb; }
.analysis-flow .flow-description { grid-area: description; margin: 0; color: #4b657a; font-size: 14px; line-height: 1.6; }
.analysis-flow .flow-card-footer {
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  margin-top: auto; padding-top: 15px; border-top: 1px solid #e4ebf1;
}
.analysis-flow .stage-state:not(:empty), .analysis-flow .psma-result:not(:empty) { margin-bottom: 16px; }
@container (width > 720px) {
  /* Neighbouring cards share tracks for heading, model, results, timing and actions. */
  .analysis-flow .flow-card {
    display: grid;
    grid-row: span 5;
    grid-template-rows: subgrid;
    row-gap: 0;
  }
  .analysis-flow .flow-card-heading { grid-row: 1; align-self: start; }
  .analysis-flow .model-field { grid-row: 2; align-self: start; }
  .analysis-flow .stage-state, .analysis-flow .psma-result { grid-row: 3; }
  .analysis-flow .stage-state { display: flex; flex-direction: column; }
  .analysis-flow .stage-results { flex-grow: 1; align-content: start; }
  .analysis-flow .flow-card-footer {
    display: grid;
    grid-row: 4 / span 2;
    grid-template-rows: subgrid;
    row-gap: 8px;
    justify-content: stretch;
    align-items: start;
    margin-top: 0;
  }
  .analysis-flow .execution-info, .analysis-flow .psma-duration { grid-row: 1; }
  .analysis-flow .execution-info {
    display: grid;
    grid-template-columns: minmax(0, 1fr) auto auto;
    align-items: baseline;
  }
  .analysis-flow .device-name { justify-self: start; }
  .analysis-flow .stage-timing[open] { grid-column: 1 / -1; }
  .analysis-flow .stage-actions, .analysis-flow .psma-actions { grid-row: 2; align-self: end; }
}
@container (max-width: 720px) {
  .analysis-flow .flow-card { min-height: 250px; }
}
.analysis-flow .flow-card-footer .el-button + .el-button { margin-left: 0; }
</style>
