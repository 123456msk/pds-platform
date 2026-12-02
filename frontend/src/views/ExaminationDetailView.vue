<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { CircleCheck, Delete, Plus, Upload, View, Right, Warning } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { patientsApi } from '../api/patients'
import { imagingApi } from '../api/imaging'
import { ApiError } from '../api/client'
import WorkflowHeader from '../components/WorkflowHeader.vue'
import { workflowApi, canEnterAnalysis, isOneClickActive, type Workflow } from '../api/workflow'
import ImagingImportDialog from '../components/ImagingImportDialog.vue'
import SeriesPreviewDialog from '../components/SeriesPreviewDialog.vue'
import ImagingSeriesPanel from '../components/ImagingSeriesPanel.vue'
import ImagingImportTasks from '../components/ImagingImportTasks.vue'
import { useImagingImportsStore } from '../stores/imagingImports'
import { imagingGroups, type ModalityGroup } from '../utils/imagingGroups'
import { recordEditingState } from '../utils/recordEditing'
const recordReadonly = recordEditingState.readonly
import type { ExaminationRecord, ImagingSeriesRecord, ImagingSummary, Modality, PatientRecord } from '../types'

const workflowHeader = ref<InstanceType<typeof WorkflowHeader>>()
const workflowState = ref<Workflow>()
const reviewingGroup = ref<string | null>(null)
const confirming = computed(() => reviewingGroup.value !== null)
const reviewIssues = ref<Record<number, string>>({})
const preview = ref<InstanceType<typeof SeriesPreviewDialog>>()
const previewLoading = ref('')
let previewRequest = 0
async function viewGroup(group: ModalityGroup) {
  const request = ++previewRequest
  const exam = examinationId.value
  previewLoading.value = group.key
  try {
    const { items } = await imagingApi.series(exam)
    if (request !== previewRequest || exam !== examinationId.value) return
    const matches = items.filter(row => row.modality === group.modality && row.series_type === group.seriesType)
    if (matches.length) preview.value?.open(matches)
    else ElMessage.info('影像正在上传或处理中，就绪后即可查看')
  } catch (e) { if (request === previewRequest && exam === examinationId.value) ElMessage.error((e as Error).message) }
  finally { if (request === previewRequest) previewLoading.value = '' }
}
async function refreshReview() { reviewIssues.value = {}; await Promise.all([load(true), workflowHeader.value?.refresh()]) }
async function confirmSeries(group?: ModalityGroup) {
  if (!canConfirm.value || (group && groupReviewed(group) !== false)) return
  const eid = examinationId.value
  reviewingGroup.value = group?.key ?? 'all'
  try {
    const result = await workflowApi.confirmSeries(eid, group)
    if (eid !== examinationId.value) return
    const issues = group ? { ...reviewIssues.value } : {}
    for (const item of result.items) {
      if (item.reason) issues[item.series_id] = item.reason
      else delete issues[item.series_id]
    }
    reviewIssues.value = issues
    if (!group || result.skipped) showReview.value = true
    await Promise.all([load(true), workflowHeader.value?.refresh()])
    if (eid !== examinationId.value) return
    if (result.skipped) {
      const scope = group ? group.label + '：' : ''
      ElMessage.warning(`${scope}已核查 ${result.confirmed + result.already_confirmed} 个序列，${result.skipped} 个待处理。请查看序列明细。`)
    }
    else if (group) ElMessage.success(`${group.label} 已核查`)
    else if (reviewedCount.value < seriesCount.value) ElMessage.warning('仍有序列未就绪，请查看序列明细。')
    else ElMessage.success('全部序列已核查')
  } catch (e) { if (eid === examinationId.value) ElMessage.error((e as Error).message) }
  finally { reviewingGroup.value = null }
}

const route = useRoute()
const router = useRouter()
const imports = useImagingImportsStore()
const examinationId = computed(() => Number(route.params.examinationId))
const activeImports = computed(() => imports.activeTasks.filter(task => task.examinationId === examinationId.value))
const examTasks = computed(() => imports.tasks.filter(task => task.examinationId === examinationId.value))
const localSeries = computed(() => examTasks.value.flatMap(task => task.local.series))
const hasMriTask = computed(() => activeImports.value.some(task => task.modality === 'MRI'))
const hasPetctTask = computed(() => activeImports.value.some(task => task.modality !== 'MRI'))
const mutationsDisabled = computed(() => recordReadonly.value || activeImports.value.length > 0 || !!workflowState.value?.archived)
const importInProgress = computed(() => activeImports.value.length > 0 || (workflowState.value?.active_imports ?? 0) > 0)
const analysisAvailable = computed(() => !confirming.value && canEnterAnalysis(workflowState.value, importInProgress.value))
const seriesCount = computed(() => workflowState.value?.series.length ?? 0)
const reviewedCount = computed(() => workflowState.value?.series.filter(row => row.can_analyze).length ?? 0)
const pendingCount = computed(() => seriesCount.value - reviewedCount.value)
const analysisRunning = computed(() => isOneClickActive(workflowState.value?.one_click)
  || Object.values(workflowState.value?.stages ?? {}).some(job => ['queued', 'running'].includes(job.status)))
const canConfirm = computed(() => pendingCount.value > 0 && !mutationsDisabled.value && !confirming.value && !importInProgress.value && !analysisRunning.value)
const reviewByGroup = computed(() => {
  const states = new Map<string, boolean>()
  for (const row of workflowState.value?.series ?? []) {
    const key = `${row.modality}:${row.series_type}`
    states.set(key, (states.get(key) ?? true) && row.can_analyze)
  }
  return states
})
function groupReviewed(group: ModalityGroup) {
  return reviewByGroup.value.get(`${group.modality}:${group.seriesType}`)
}
const reviewHint = computed(() => {
  if (importInProgress.value) return '影像正在导入，处理完成后可核查序列。'
  if (confirming.value) return '正在核查序列…'
  if (!workflowState.value) return '正在读取序列核查状态…'
  if (!seriesCount.value) return '导入影像后即可核查序列。'
  if (analysisAvailable.value) return `${seriesCount.value} 个序列已完成核查，可进入影像分析。`
  if (pendingCount.value) return `还有 ${pendingCount.value} 个序列待核查，可展开查看序列明细。`
  return workflowState.value.problems.join('。') || '请查看序列明细，核对分析所需的影像。'
})
const importingMri = computed(() => activeImports.value.some(task => task.modality === 'MRI'))
const importingPetct = computed(() => activeImports.value.some(task => task.modality !== 'MRI'))

const patient = ref<PatientRecord | null>(null)
const exam = ref<ExaminationRecord | null>(null)
const summary = ref<ImagingSummary | null>(null)
const loading = ref(false)
const error = ref('')
const refreshError = ref('')
const showReview = ref(false)
const series = ref<ImagingSeriesRecord[]>([])

// 导入弹窗状态
const importVisible = ref(false)
const importModality = ref<Modality>('MRI')
const importSlotLabel = ref('')

// 按模态类型汇总（基于轻量 summary，无需加载全量序列）
const MRI_TYPE_ORDER = ['T2WI', 'DWI', 'ADC']
const PETCT_TYPE_ORDER = ['CT', 'PET']
const mriGroups = computed(() => imagingGroups(summary.value, localSeries.value, MRI_TYPE_ORDER, ['MRI']))
const petctGroups = computed(() => imagingGroups(summary.value, localSeries.value, PETCT_TYPE_ORDER, ['CT', 'PET']))
const hasMri = computed(() => mriGroups.value.length > 0)
const hasPetct = computed(() => petctGroups.value.length > 0)

function typeBadgeClass(modality: Modality) {
  return modality === 'MRI' ? 'badge-mri' : modality === 'CT' ? 'badge-ct' : 'badge-pet'
}

function openImport(modality: Modality) {
  if (recordReadonly.value) return
  importModality.value = modality
  importSlotLabel.value = modality === 'MRI' ? 'MRI' : 'PSMA PET/CT'
  importVisible.value = true
}

async function removeGroup(group: ModalityGroup) {
  if (recordReadonly.value) return
  try {
    await ElMessageBox.confirm(`确定删除「${group.label}」模态下的所有影像（${group.seriesCount} 个序列）吗？该操作不可恢复。`, '删除模态影像', { type: 'warning', confirmButtonText: '确认删除', cancelButtonText: '取消' })
  } catch { return }
  try {
    await imagingApi.removeByModality(examinationId.value, group.modality, group.seriesType)
    ElMessage.success('已删除')
    await load()
  } catch (e) { ElMessage.error((e as Error).message) }
}

async function clearModality(modality: Modality) {
  if (recordReadonly.value) return
  const label = modality === 'MRI' ? 'MRI' : 'PSMA PET/CT'
  try {
    await ElMessageBox.confirm(`确定清空「${label}」模块下的所有影像吗？该操作不可恢复。`, '清空模块影像', { type: 'warning', confirmButtonText: '确认清空', cancelButtonText: '取消' })
  } catch { return }
  try {
    if (modality === 'MRI') {
      await imagingApi.removeByModality(examinationId.value, 'MRI')
    } else {
      // PET/CT 模块包含 CT 与 PET 两种模态
      await Promise.all([
        imagingApi.removeByModality(examinationId.value, 'PET'),
        imagingApi.removeByModality(examinationId.value, 'CT'),
      ])
    }
    ElMessage.success('已清空')
    await load()
  } catch (e) { ElMessage.error((e as Error).message) }
}

let loadVersion = 0
let disposed = false
let refreshTimer: ReturnType<typeof setTimeout> | undefined
async function load(quiet = false) {
  const version = ++loadVersion
  const eid = examinationId.value
  const patientId = Number(route.params.patientId)
  const isCurrent = () => !disposed && version === loadVersion && eid === examinationId.value
  if (!quiet) loading.value = true
  if (!quiet) error.value = ''
  refreshError.value = ''
  const terminalIds = examTasks.value.filter(task => ['ready', 'failed'].includes(task.stage)).map(task => task.id)
  // Import completion can coincide with a brief service outage. Retry only the
  // failed read; never resubmit an upload or discard a previously loaded page.
  async function read<T>(operation: () => Promise<T>): Promise<T> {
    for (let attempt = 0; ; attempt++) {
      try { return await operation() }
      catch (e) {
        const temporary = e instanceof ApiError && (e.status === 0 || e.status === 408 || e.status === 429 || e.status >= 500)
        if (!temporary || attempt >= 2 || !isCurrent()) throw e
        await new Promise(resolve => setTimeout(resolve, (attempt + 1) * 600))
        if (!isCurrent()) throw e
      }
    }
  }
  try {
    // The patient and examination do not change when an import completes.
    // Background refreshes only read the image summary and optional details.
    const [profile, record, sum, detail] = await Promise.all([
      quiet && patient.value?.id === patientId ? Promise.resolve(patient.value) : read(() => patientsApi.detail(patientId)),
      quiet && exam.value?.id === eid ? Promise.resolve(exam.value) : read(() => patientsApi.examination(patientId, eid)),
      read(() => imagingApi.summary(eid)),
      showReview.value ? read(() => imagingApi.series(eid)) : Promise.resolve({ items: [] as ImagingSeriesRecord[] }),
    ])
    if (!isCurrent()) return
    patient.value = profile
    exam.value = record
    error.value = ''
    // Keep the pre-import snapshot until all local previews can be replaced.
    // A server job may commit before its next poll, so merging a fresh summary
    // into those previews would count the same upload twice.
    if (activeImports.value.some(task => task.local.series.length > 0) && imports.summaries[eid]) summary.value = imports.summaries[eid]
    else {
      summary.value = sum
      imports.summaries[eid] = sum
      imports.acknowledge(terminalIds)
    }
    series.value = detail.items
  } catch (e) {
    if (isCurrent()) {
      const unavailable = e instanceof ApiError && [401, 403, 404].includes(e.status)
      if (exam.value?.id === eid && !unavailable) refreshError.value = '影像信息暂未刷新：' + (e as Error).message
      else { error.value = (e as Error).message; exam.value = null }
    }
  } finally { if (isCurrent()) loading.value = false }
}

function resumeImports() { void imports.resume(Number(route.params.patientId), examinationId.value) }

onMounted(() => { void load(); resumeImports() })
watch(() => route.fullPath, () => {
  showReview.value = false
  reviewIssues.value = {}
  importVisible.value = false
  workflowState.value = undefined
  patient.value = null
  exam.value = null
  summary.value = null
  refreshError.value = ''
  void load()
  resumeImports()
})
watch(() => imports.examinationRevisions[examinationId.value], () => {
  if (refreshTimer) clearTimeout(refreshTimer)
  // Several modalities can finish together; update the page once per batch.
  refreshTimer = setTimeout(() => { void load(true) }, 150)
})
onBeforeUnmount(() => {
  disposed = true
  loadVersion++
  previewRequest++
  if (refreshTimer) clearTimeout(refreshTimer)
})
async function toggleReview() { showReview.value = !showReview.value; if (showReview.value) await load(true) }
</script>

<template>
  <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false" class="page-alert"><template #default><ElButton link type="primary" @click="load()">重新加载</ElButton></template></ElAlert>
  <ElAlert v-if="refreshError" :title="refreshError" type="warning" show-icon :closable="false" class="page-alert"><template #default><ElButton link type="primary" @click="load(true)">刷新影像信息</ElButton></template></ElAlert>
  <ElSkeleton v-if="loading" :rows="8" animated class="content-panel skeleton-panel" />

  <template v-else-if="exam">
    <WorkflowHeader ref="workflowHeader" current="images" @loaded="workflowState=$event" />
    <!-- 两大模块：MRI 与 PSMA PET/CT -->
    <section class="module-cards">
      <!-- MRI 模块 -->
      <div class="module-card content-panel">
        <div class="module-head">
          <div class="module-head-left">
            <span class="group-badge badge-mri">MRI</span>
            <div class="module-title">
              <h3>磁共振影像</h3>
              <p>完整 T2WI / DWI / ADC 序列</p>
            </div>
          </div>
          <ElButton v-if="hasMri" link type="danger" :icon="Delete" :disabled="mutationsDisabled" @click="clearModality('MRI')">清空</ElButton>
        </div>

        <div class="module-divider" />

        <!-- 已上传序列列表（按模态类型汇总） -->
        <div v-if="mriGroups.length" class="series-list">
          <div v-for="g in mriGroups" :key="g.key" class="series-item">
            <div class="series-meta">
              <div class="series-meta-top">
                <span class="series-type" :class="typeBadgeClass(g.modality)">{{ g.label }}</span>
                <span v-if="g.seriesCount > 1" class="series-multi">{{ g.seriesCount }} 个序列</span>
              </div>
              <p class="series-desc" :title="g.description">{{ g.description || '—' }}</p>
              <p class="series-stat">{{ g.sliceCount }} 张切片 · {{ g.width }}×{{ g.height }} · {{ g.fileFormat }}</p>
            </div>
            <div class="series-actions">
              <ElButton size="small" plain type="primary" :icon="View" :loading="previewLoading === g.key" @click="viewGroup(g)">查看</ElButton>
              <ElButton size="small" plain :type="groupReviewed(g) ? 'success' : 'primary'"
                :aria-label="groupReviewed(g) ? `${g.label} 已核查` : `核查 ${g.label}`"
                :disabled="!canConfirm || groupReviewed(g) !== false" :loading="reviewingGroup === g.key"
                @click="confirmSeries(g)">{{ groupReviewed(g) ? '已核查' : '核查' }}</ElButton>
            <ElButton class="series-del" type="danger" link size="small" :icon="Delete" :disabled="mutationsDisabled" @click="removeGroup(g)">删除</ElButton>
            </div>
          </div>
        </div>
        <div v-else class="series-empty">
          <ElIcon :size="28"><Upload /></ElIcon>
          <p>{{ hasMriTask ? '已选择 MRI 影像文件' : '尚未导入 MRI 影像' }}</p>
          <span>{{ hasMriTask ? '文件详情请查看下方序列核查' : '上传后自动识别 T2WI / DWI / ADC 目标序列' }}</span>
        </div>

        <div class="module-actions">
          <ElButton type="primary" :icon="Plus" :disabled="recordReadonly || importingMri || workflowState?.archived" @click="openImport('MRI')">导入影像</ElButton>
          <span class="module-tip">支持选择文件、文件夹或 ZIP，可多次导入累加</span>
        </div>
      </div>

      <!-- PSMA PET/CT 模块 -->
      <div class="module-card content-panel">
        <div class="module-head">
          <div class="module-head-left">
            <span class="group-badge badge-pet">PSMA PET/CT</span>
            <div class="module-title">
              <h3>前列腺特异性膜抗原 PET/CT</h3>
              <p>CT 影像 / PET 影像</p>
            </div>
          </div>
          <ElButton v-if="hasPetct" link type="danger" :icon="Delete" :disabled="mutationsDisabled" @click="clearModality('PET')">清空</ElButton>
        </div>

        <div class="module-divider" />

        <!-- 已上传序列列表（按模态类型汇总） -->
        <div v-if="petctGroups.length" class="series-list">
          <div v-for="g in petctGroups" :key="g.key" class="series-item">
            <div class="series-meta">
              <div class="series-meta-top">
                <span class="series-type" :class="typeBadgeClass(g.modality)">{{ g.label }}</span>
                <span v-if="g.seriesCount > 1" class="series-multi">{{ g.seriesCount }} 个序列</span>
              </div>
              <p class="series-desc" :title="g.description">{{ g.description || '—' }}</p>
              <p class="series-stat">{{ g.sliceCount }} 张切片 · {{ g.width }}×{{ g.height }} · {{ g.fileFormat }}</p>
            </div>
            <div class="series-actions">
              <ElButton size="small" plain type="primary" :icon="View" :loading="previewLoading === g.key" @click="viewGroup(g)">查看</ElButton>
              <ElButton size="small" plain :type="groupReviewed(g) ? 'success' : 'primary'"
                :aria-label="groupReviewed(g) ? `${g.label} 已核查` : `核查 ${g.label}`"
                :disabled="!canConfirm || groupReviewed(g) !== false" :loading="reviewingGroup === g.key"
                @click="confirmSeries(g)">{{ groupReviewed(g) ? '已核查' : '核查' }}</ElButton>
            <ElButton class="series-del" type="danger" link size="small" :icon="Delete" :disabled="mutationsDisabled" @click="removeGroup(g)">删除</ElButton>
            </div>
          </div>
        </div>
        <div v-else class="series-empty">
          <ElIcon :size="28"><Upload /></ElIcon>
          <p>{{ hasPetctTask ? '已选择 PET/CT 影像文件' : '尚未导入 PET/CT 影像' }}</p>
          <span>{{ hasPetctTask ? '文件详情请查看下方序列核查' : '上传后自动识别 CT 与 PET 序列' }}</span>
        </div>

        <div class="module-actions">
          <ElButton type="primary" :icon="Plus" :disabled="recordReadonly || importingPetct || workflowState?.archived" @click="openImport('PET')">导入影像</ElButton>
          <span class="module-tip">支持选择文件、文件夹或 ZIP，可多次导入累加</span>
        </div>
      </div>
    </section>

    <section class="content-panel review-panel">
      <div class="review-heading">
        <div class="review-summary">
          <ElIcon :size="19" aria-hidden="true"><CircleCheck v-if="analysisAvailable" /><Warning v-else /></ElIcon>
          <div>
            <h3>
              序列核查
              <span v-if="workflowState">{{ reviewedCount }} / {{ seriesCount }} 已完成</span>
            </h3>
            <p role="status">{{ reviewHint }}</p>
          </div>
        </div>
        <div class="review-actions">
          <ElButton :aria-expanded="showReview" aria-controls="review-details" @click="toggleReview">
            {{ showReview ? '收起序列明细' : '查看序列明细' }}
          </ElButton>
          <ElButton class="confirm-series" :loading="reviewingGroup === 'all'" :disabled="!canConfirm" @click="confirmSeries()">一键核查</ElButton>
          <ElButton type="primary" class="enter-analysis" :disabled="!analysisAvailable"
            @click="router.push(`/patients/${route.params.patientId}/examinations/${examinationId}/analysis`)">进入影像分析<ElIcon aria-hidden="true"><Right /></ElIcon></ElButton>
        </div>
      </div>
      <ElAlert v-if="workflowState?.one_click_blocker" class="pet-reference-warning" type="warning" show-icon :closable="false"
        title="PET/CT 空间关系待核验" :description="workflowState.one_click_blocker" />
      <ImagingImportTasks :examination-id="examinationId" />
      <div id="review-details" :hidden="!showReview">
        <ImagingSeriesPanel v-if="showReview" :examination-id="examinationId" :series="series" :review-issues="reviewIssues" :disabled="mutationsDisabled || confirming" @changed="refreshReview" />
      </div>
    </section>
    <SeriesPreviewDialog ref="preview" :examination-id="examinationId" />
    <ImagingImportDialog :key="examinationId" v-model="importVisible" :patient-id="Number(route.params.patientId)" :examination-id="examinationId" :modality="importModality" :slot-label="importSlotLabel" />
  </template>
</template>

<style scoped>
.review-panel { margin-top: 16px; padding: 16px 20px; border: 1px solid #d3dfe9; border-radius: 9px; color: #173955; }
.review-heading, .review-summary { display: flex; align-items: center; gap: 16px; }
.review-heading { justify-content: space-between; flex-wrap: wrap; }
.review-heading h3 { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 14px; font-size: 16px; line-height: 1.4; margin: 0; }
.review-heading p { font-size: 13px; line-height: 1.5; color: #526b80; margin: 3px 0 0; }
.review-summary > .el-icon { flex: none; }
.review-panel :deep(.import-tasks), #review-details:not([hidden]) { margin: 16px 0 0; }
.pet-reference-warning { margin-top: 16px; }
.review-panel :deep(.series-group:first-child) { margin-top: 16px; }

.module-cards { display: grid; grid-template-columns: repeat(2, 1fr); gap: 16px; align-items: stretch; }
.module-card { padding: 20px 24px; display:flex; flex-direction:column; min-width:0; }
.module-head { display: flex; align-items: center; justify-content: space-between; }
.module-head-left { display: flex; align-items: center; gap: 12px; }
.group-badge { display: inline-block; padding: 4px 10px; border-radius: 4px; font-size: 13px; font-weight: 600; color: #fff; flex-shrink: 0; }
.badge-mri { background: #2467b2; }
.badge-ct { background: #278568; }
.badge-pet { background: #b7791f; }
.module-title h3 { font-size: 16px; font-weight: 600; color: #1f2937; margin: 0; }
.module-title p { font-size: 12px; color: #98a2b3; margin: 4px 0 0; }
.module-divider { height: 1px; background: #edf0f4; margin: 16px 0; }

.series-list { display: flex; flex-direction: column; gap: 12px; max-height: 380px; overflow-y: auto; }
.series-item { display: flex; align-items: center; gap: 14px; padding: 12px 14px; border: 1px solid #edf0f4; border-radius: 8px; background: #fafbfc; }
.series-meta { flex: 1; min-width: 0; }
.series-meta-top { display: flex; align-items: center; gap: 8px; }
.series-type { display: inline-block; padding: 2px 8px; border-radius: 4px; font-size: 12px; font-weight: 600; color: #fff; }
.series-multi { font-size: 11px; color: #98a2b3; }
.series-desc { font-size: 12px; color: #667085; margin: 6px 0 2px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.series-stat { font-size: 11px; color: #98a2b3; margin: 0; }
.series-actions { display:flex; align-items:center; gap:8px; flex-shrink:0; }
.series-actions .el-button + .el-button { margin-left:0; }

.series-empty { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px; padding: 28px 0; color: #98a2b3; border: 1px dashed #d0d7e2; border-radius: 8px; text-align: center; }
.series-empty .el-icon { color: #c0c7d1; }
.series-empty p { margin: 0; font-size: 13px; color: #667085; }
.series-empty span { font-size: 12px; }

.module-actions { display: flex; align-items: center; gap: 12px; margin-top: auto; padding-top:20px; }
.module-tip { font-size: 11px; color: #98a2b3; }

.review-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.review-actions .el-button + .el-button { margin-left:0; }
.review-actions .el-button { min-height: 38px; font-weight: 600; }
.confirm-series { --el-button-text-color: #17588f; --el-button-disabled-text-color: #86a8c5; --el-button-disabled-border-color: #d3e0ec; }
.enter-analysis { --el-button-bg-color: #205fa4; --el-button-border-color: #205fa4; }
.enter-analysis .el-icon { margin-left: 7px; }
@media(max-width:600px) { .review-heading { align-items:flex-start; flex-direction:column; }.review-actions { flex-wrap:wrap; }.module-head-left { align-items:flex-start; }.series-item { flex-wrap:wrap; }.series-meta{flex-basis:100%;}.series-actions{margin-left:auto;}.module-actions{flex-wrap:wrap;} }
@media (max-width: 900px) { .module-cards { grid-template-columns: 1fr; } }
</style>
