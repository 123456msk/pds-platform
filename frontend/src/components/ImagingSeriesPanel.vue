<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Delete, View } from '@element-plus/icons-vue'
import SeriesPreviewDialog from './SeriesPreviewDialog.vue'
import NiftiIntensityDialog from './NiftiIntensityDialog.vue'
import { imagingApi } from '../api/imaging'
import type { ImagingSeriesRecord, SeriesType } from '../types'

const props = defineProps<{ examinationId: number; series: ImagingSeriesRecord[]; disabled?: boolean; reviewIssues?: Record<number, string> }>()
const emit = defineEmits<{ changed: [] }>()
const route = useRoute(), router = useRouter()
const selectedIds = ref<number[]>([]), details = ref<ImagingSeriesRecord>()
const detailsVisible = computed({ get: () => !!details.value, set: value => { if (!value) details.value = undefined } })
watch(() => props.series, rows => { selectedIds.value = selectedIds.value.filter(id => rows.some(row => row.id === id)) })
function selectionChanged(group: { items: ImagingSeriesRecord[] }, selected: ImagingSeriesRecord[]) {
  const ids = new Set(group.items.map(row => row.id))
  selectedIds.value = [...selectedIds.value.filter(id => !ids.has(id)), ...selected.map(row => row.id)]
}
function viewSelected() {
  if (!selectedIds.value.length) return
  const path = '/patients/' + route.params.patientId + '/examinations/' + props.examinationId + '/reading'
  void router.push({ path, query: { seriesIds: selectedIds.value.join(',') } })
}
const preview = ref<InstanceType<typeof SeriesPreviewDialog>>()
const intensityDialog = ref<InstanceType<typeof NiftiIntensityDialog>>()
const seriesTypeOptions: { label: string; value: SeriesType }[] = [
  { label: 'T2WI', value: 'T2WI' }, { label: 'DWI', value: 'DWI' }, { label: 'ADC', value: 'ADC' },
  { label: 'CT', value: 'CT' }, { label: 'PET', value: 'PET' }, { label: '其他', value: 'other' },
]
const reviewStatusText: Record<string, string> = { pending: '待核对', needs_review: '待核对', confirmed: '已确认' }
const reviewStatusType: Record<string, string> = { pending: 'warning', needs_review: 'warning', confirmed: 'success' }

// 按模态分组展示
const groups = computed(() => {
  const order: { key: string; label: string; modality: string; types: string[] }[] = [
    { key: 'MRI', label: 'MRI', modality: 'MRI', types: ['T2WI', 'DWI', 'ADC'] },
    { key: 'CT', label: 'CT', modality: 'CT', types: ['CT'] },
    { key: 'PET', label: 'PET', modality: 'PET', types: ['PET'] },
  ]
  return order.map(g => ({
    ...g,
    items: props.series.filter(s => s.modality === g.modality),
  })).filter(g => g.items.length > 0)
})

function statusText(row: ImagingSeriesRecord) {
  if (row.parse_status === 'failed' || row.conversion_status === 'failed') return '处理失败'
  if (row.parse_status !== 'ready' || row.conversion_status !== 'ready') return '处理中'
  return reviewStatusText[row.review_status] || '待核对'
}
function statusType(row: ImagingSeriesRecord) {
  if (statusText(row) === '处理失败') return 'danger'
  if (statusText(row) === '处理中') return 'info'
  return (reviewStatusType[row.review_status] || 'info') as 'warning' | 'success' | 'info'
}
function diffusionLabel(row: ImagingSeriesRecord) {
  const volumes = row.model_input_metadata?.volumes
  if (!volumes?.length) return ''
  return `${volumes.length} 组影像 · b=${[...new Set(volumes.map(v => v.b_value_s_per_mm2))].join(' / ')}`
}

async function changeType(row: ImagingSeriesRecord, value: SeriesType) {
  if (props.disabled) return
  try {
    await imagingApi.classify(props.examinationId, row.id, { series_type: value })
    ElMessage.success('分类已更新')
    emit('changed')
  } catch (e) { ElMessage.error((e as Error).message) }
}

function openPreview(row: ImagingSeriesRecord) { preview.value?.open([row]) }

async function remove(row: ImagingSeriesRecord) {
  if (props.disabled) return
  try {
    await ElMessageBox.confirm(`确定移除序列「${row.series_description || row.series_type}」吗？该操作会删除原始文件，不可恢复。`, '移除序列', { type: 'warning', confirmButtonText: '确认移除', cancelButtonText: '取消' })
  } catch { return }
  try {
    await imagingApi.remove(props.examinationId, row.id)
    ElMessage.success('已移除')
    emit('changed')
  } catch (e) { ElMessage.error((e as Error).message) }
}

async function confirm(row: ImagingSeriesRecord) {
  if (props.disabled) return
  try { await imagingApi.confirm(props.examinationId, row.id); ElMessage.success('核查已确认'); emit('changed') }
  catch (e) { ElMessage.error((e as Error).message) }
}

</script>

<template>
  <div>
    <div class="selection-bar"><span>{{ selectedIds.length ? '已选择 ' + selectedIds.length + ' 个序列' : '勾选需要一起查看的序列' }}</span><ElButton type="primary" plain :icon="View" :disabled="!selectedIds.length" @click="viewSelected">查看所选</ElButton></div>
    <div v-for="group in groups" :key="group.key" class="series-group">
      <div class="series-group-head">
        <span class="series-group-label" :class="`group-${group.key.toLowerCase()}`">{{ group.label }}</span>
        <span class="series-group-count">{{ group.items.length }} 个序列 · {{ group.items.reduce((n, s) => n + s.slice_count, 0) }} 张切片</span>
      </div>
      <ElTable :data="group.items" row-key="id" class="case-table" empty-text="暂无影像序列" @selection-change="selectionChanged(group, $event)">
        <ElTableColumn type="selection" width="42" :reserve-selection="true" :selectable="(row: ImagingSeriesRecord) => row.conversion_status === 'ready'" />
        <ElTableColumn label="序列类型" width="130"><template #default="{ row }"><ElSelect :disabled="disabled" :model-value="row.series_type" size="small" style="width: 100px" @change="(v: SeriesType) => changeType(row, v)"><ElOption v-for="o in seriesTypeOptions" :key="o.value" :label="o.label" :value="o.value" /></ElSelect></template></ElTableColumn>
        <ElTableColumn label="原始序列描述" min-width="160"><template #default="{ row }">{{ row.series_description || '—' }}<div v-if="reviewIssues?.[row.id] || row.conversion_error || row.error" class="series-issue">{{ reviewIssues?.[row.id] || row.conversion_error || row.error }}</div></template></ElTableColumn>
        <ElTableColumn label="格式" width="80"><template #default="{ row }">{{ row.file_format }}</template></ElTableColumn>
        <ElTableColumn label="切片数" width="80"><template #default="{ row }">{{ row.slice_count }}</template></ElTableColumn>
        <ElTableColumn label="分辨率" width="110"><template #default="{ row }">{{ row.width }}×{{ row.height }}</template></ElTableColumn>
        <ElTableColumn label="状态" width="100"><template #default="{ row }"><ElTag :type="statusType(row)" size="small">{{ statusText(row) }}</ElTag></template></ElTableColumn>
        <ElTableColumn label="操作" width="280" fixed="right"><template #default="{ row }"><ElButton size="small" plain type="primary" :icon="View" @click="openPreview(row)">查看</ElButton><ElButton link @click="details = row">详情</ElButton><ElButton v-if="row.review_status !== 'confirmed'" link type="primary" :disabled="disabled || row.conversion_status !== 'ready' || row.parse_status !== 'ready'" @click="confirm(row)">确认核查</ElButton><ElButton link type="danger" :disabled="disabled" :icon="Delete" @click="remove(row)">移除</ElButton></template></ElTableColumn>
      </ElTable>
    </div>

    <ElDrawer v-model="detailsVisible" title="序列详情" size="min(480px, 95vw)">
      <template v-if="details"><h3>{{ details.series_description || details.series_type }}</h3><ElDescriptions :column="1" border><ElDescriptionsItem label="序列">{{ details.series_type }}</ElDescriptionsItem><ElDescriptionsItem label="格式">{{ details.file_format }}</ElDescriptionsItem><ElDescriptionsItem label="原始尺寸">{{ details.width }} × {{ details.height }} × {{ details.slice_count }}</ElDescriptionsItem><ElDescriptionsItem v-if="details.standard_shape?.length" label="标准影像尺寸">{{ details.standard_shape.slice(0, 3).join(' × ') }}</ElDescriptionsItem><ElDescriptionsItem label="状态">{{ statusText(details) }}</ElDescriptionsItem><ElDescriptionsItem v-if="diffusionLabel(details)" label="影像组">{{ diffusionLabel(details) }}</ElDescriptionsItem></ElDescriptions><div class="detail-actions"><ElButton v-if="details.file_format === 'nifti' && ['CT', 'PET'].includes(details.modality)" :disabled="disabled || details.conversion_status !== 'ready'" @click="intensityDialog?.open(details)">强度单位与换算</ElButton><a v-if="details.conversion_status === 'ready' && details.model_input_url" :href="details.model_input_url" download>下载影像</a></div></template>
    </ElDrawer>
    <SeriesPreviewDialog ref="preview" :examination-id="examinationId" />
    <NiftiIntensityDialog ref="intensityDialog" :examination-id="examinationId" :disabled="disabled" @changed="emit('changed')" />
  </div>
</template>

<style scoped>
.selection-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:16px;color:#7a879a;font-size:13px}.series-issue{font-size:12px;line-height:1.5;color:#b66424;margin-top:4px}.detail-actions{display:flex;gap:16px;align-items:center;margin-top:20px}.detail-actions a{color:#2467b2}
.series-group { margin-bottom: 20px; }
.series-group:last-child { margin-bottom: 0; }
.series-group-head { display: flex; align-items: center; gap: 10px; margin-bottom: 10px; }
.series-group-label { display: inline-block; padding: 3px 10px; border-radius: 4px; font-size: 12px; font-weight: 600; color: #fff; }
.group-mri { background: #2467b2; }
.group-ct { background: #278568; }
.group-pet { background: #b7791f; }
.series-group-count { color: #98a2b3; font-size: 12px; }
</style>

