<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { patientsApi } from '../../api/patients'
import { imagingApi } from '../../api/imaging'
import { readingApi, type ReadingSource } from '../../api/reading'
import type { ExaminationRecord, ImagingSeriesRecord, Modality } from '../../types'
import { recordEditingState } from '../../utils/recordEditing'
import { useImagingImportsStore } from '../../stores/imagingImports'
import ImagingImportDialog from '../ImagingImportDialog.vue'

const visible=defineModel<boolean>({default:false})
const props=defineProps<{patientId:number;examinationId:number;existingIds:string[]}>()
const emit=defineEmits<{added:[sources:ReadingSource[]]}>()
const imports=useImagingImportsStore(),examId=ref(0),page=ref(1),total=ref(0),examinations=ref<ExaminationRecord[]>([])
const series=ref<ImagingSeriesRecord[]>([]),selected=ref<number[]>([]),busy=ref(false),error=ref('')
const importVisible=ref(false),modality=ref<Modality>('MRI')
const activeImports=computed(()=>imports.activeTasks.filter(task=>task.examinationId===props.examinationId))
let version=0
async function loadExams(){
  try{const value=await patientsApi.examinations(props.patientId,page.value);examinations.value=value.items;total.value=value.total}
  catch(cause){error.value=cause instanceof Error?cause.message:'读取检查失败'}
}
async function loadSeries(){
  const serial=++version;if(!visible.value||!examId.value)return
  busy.value=true;error.value='';selected.value=[]
  try{const value=await imagingApi.series(examId.value);if(serial===version)series.value=value.items.filter(item=>item.conversion_status==='ready'&&item.nifti_path)}
  catch(cause){if(serial===version)error.value=cause instanceof Error?cause.message:'读取序列失败'}
  finally{if(serial===version)busy.value=false}
}
watch(visible,value=>{if(value){page.value=1;examId.value=props.examinationId;void loadExams();void loadSeries()}else version++})
watch(examId,loadSeries)
watch(()=>imports.revision,()=>{if(visible.value&&examId.value===props.examinationId)void loadSeries()})
function toggleSeries(id:number){if(props.existingIds.includes(`series-${id}`))return;selected.value=selected.value.includes(id)?selected.value.filter(value=>value!==id):[...selected.value,id]}
function openImport(value:Modality){modality.value=value;importVisible.value=true}
async function add(){
  if(!selected.value.length||busy.value)return
  busy.value=true;error.value=''
  try{
    const catalog=await readingApi.catalog(examId.value,undefined,selected.value)
    if(catalog.patient_id!==props.patientId)throw new Error('所选检查不属于当前患者')
    emit('added',catalog.sources.map(source=>({...source,examination_id:catalog.examination_id,editable:false})))
    visible.value=false
  }catch(cause){error.value=cause instanceof Error?cause.message:'添加影像失败'}finally{busy.value=false}
}
</script>
<template>
  <ElDialog v-model="visible" title="添加患者影像" width="min(760px,94vw)" destroy-on-close>
    <div class="patient-import"><div><strong>导入到当前检查</strong><small>影像归属于当前患者和检查，原有阅片内容保持打开。</small></div><div><ElButton size="small" :disabled="recordEditingState.readonly.value || !!activeImports.length" @click="openImport('MRI')">MRI</ElButton><ElButton size="small" :disabled="recordEditingState.readonly.value || !!activeImports.length" @click="openImport('CT')">CT</ElButton><ElButton size="small" :disabled="recordEditingState.readonly.value || !!activeImports.length" @click="openImport('PET')">PET</ElButton></div></div>
    <p v-if="activeImports.length" class="patient-note">影像正在处理，完成后会出现在下方列表。</p>
    <div class="patient-exams"><label>选择已有检查</label><ElSelect v-model="examId" aria-label="选择当前患者检查"><ElOption v-if="!examinations.some(item=>item.id===examinationId)" :value="examinationId" label="当前检查" /><ElOption v-for="item in examinations" :key="item.id" :value="item.id" :label="`${item.id===examinationId?'当前 · ':''}${item.exam_date || ''} ${item.exam_number}`" /></ElSelect><ElPagination v-if="total>10" v-model:current-page="page" :total="total" :page-size="10" small layout="prev,next" @current-change="loadExams" /></div>
    <p v-if="examId!==examinationId" class="patient-note">其他检查的影像仅作为阅片对照，不改变当前检查的分析输入。</p>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <ElCheckboxGroup v-model="selected" v-loading="busy" class="patient-series"><div v-for="item in series" :key="item.id" class="patient-series-row" @click="toggleSeries(item.id)"><ElCheckbox :value="item.id" :disabled="existingIds.includes(`series-${item.id}`)" :aria-label="item.series_description||item.series_type" @click.stop /><div><strong>{{ item.series_type.toUpperCase() }} · {{ item.series_description || item.protocol_name || `序列 ${item.id}` }}</strong><small>{{ item.width }} × {{ item.height }} × {{ item.slice_count }}<span v-if="existingIds.includes(`series-${item.id}`)"> · 已打开</span></small></div></div><ElEmpty v-if="!busy&&!series.length" description="暂无准备完成的影像" :image-size="55" /></ElCheckboxGroup>
    <template #footer><ElButton @click="visible=false">取消</ElButton><ElButton type="primary" :disabled="!selected.length||busy" @click="add">添加所选 {{ selected.length }} 个序列</ElButton></template>
  </ElDialog>
  <ImagingImportDialog v-model="importVisible" :patient-id="patientId" :examination-id="examinationId" :modality="modality" :slot-label="`${modality} · 当前检查`" />
</template>
<style scoped>
.patient-import{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:12px 0 20px;border-bottom:1px solid var(--el-border-color-light)}.patient-import strong{font-size:14px}.patient-import small{display:block;font-size:12px;line-height:1.6;color:var(--el-text-color-secondary);margin-top:5px}.patient-import>div:last-child{display:flex;gap:5px;flex-shrink:0}.patient-import .el-button{margin-left:0}.patient-exams{display:flex;gap:12px;align-items:center;margin-top:20px}.patient-exams label{white-space:nowrap;font-size:13px}.patient-exams .el-select{flex:1}.patient-note{font-size:12px;line-height:1.6;color:var(--el-text-color-secondary)}.patient-series{max-height:42vh;overflow:auto;font-size:13px;line-height:1.5;margin-top:12px}.patient-series-row{display:flex;align-items:center;gap:12px;padding:14px 0;border-bottom:1px solid var(--el-border-color-lighter)}.patient-series-row .el-checkbox{flex-shrink:0;margin-right:0}.patient-series-row>div{min-width:0;overflow-wrap:anywhere}.patient-series-row strong{font-size:13px;font-weight:500}.patient-series-row small{display:block;margin-top:5px;color:var(--el-text-color-secondary)}@media(max-width:600px){.patient-import{align-items:flex-start;flex-direction:column}.patient-exams{flex-wrap:wrap}}
</style>
