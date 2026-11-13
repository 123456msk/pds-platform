<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ArrowLeft, ArrowRight, Plus, RefreshRight, User } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { patientsApi } from '../api/patients'
import ExaminationFormDialog from '../components/ExaminationFormDialog.vue'
import PatientFormDialog from '../components/PatientFormDialog.vue'
import type { ExaminationRecord, Page, PatientRecord } from '../types'
import { openExaminationPage } from '../utils/detailTabs'
import { openWorkspacePage } from '../utils/workspaceTabs'
import { recordEditingState } from '../utils/recordEditing'
const recordReadonly=recordEditingState.readonly
const route=useRoute()
const patient=ref<PatientRecord|null>(null),result=ref<Page<ExaminationRecord>>({items:[],total:0})
const loading=ref(false),error=ref(''),adding=ref(false),editing=ref(false),deleting=ref(false),page=ref(1)
const sexLabels={male:'男',female:'女',unknown:'未填写'}
const statusTextMap: Record<string,string>={pending_import:'待导入影像',pending_review:'待核查',confirmed:'已核查'}
const statusTypeMap: Record<string,string>={pending_import:'info',pending_review:'warning',confirmed:'success'}
function statusText(status:string){return statusTextMap[status]||status}
function statusType(status:string){return (statusTypeMap[status]||'info') as 'info'|'warning'|'success'}
let version=0
async function load(){
  const id=Number(route.params.patientId),current=++version
  loading.value=true;error.value='';patient.value=null
  try{const [profile,exams]=await Promise.all([patientsApi.detail(id),patientsApi.examinations(id,page.value)]);if(current===version){patient.value=profile;result.value=exams}}
  catch(e){if(current===version)error.value=(e as Error).message}finally{if(current===version)loading.value=false}
}
async function created(){page.value=1;await load()}
async function removeExam(row: ExaminationRecord){
  if(recordReadonly.value||deleting.value)return
  deleting.value=true
  try{
    const preview=await patientsApi.examinationDeletionPreview(Number(route.params.patientId),row.id)
    if(preview.blocked){ElMessage.warning('该检查仍在导入或分析，请等待任务结束');return}
    try{await ElMessageBox.confirm(`删除检查「${row.exam_number}」及其 ${preview.counts.series} 个序列、${preview.counts.files} 个影像文件、${preview.counts.analyses} 条分析和 ${preview.counts.reports} 份报告？删除后不可恢复。`, '删除检查', {type:'warning', confirmButtonText:'删除', cancelButtonText:'取消', confirmButtonClass:'el-button--danger'})}catch{return}
    const deleted=await patientsApi.deleteExamination(Number(route.params.patientId), row.id,preview.revision)
    if(deleted.disk_cleaned)ElMessage.success('检查已删除')
    else ElMessage.warning('检查记录已删除，部分磁盘文件未清理，请联系管理员')
    // 若当前页删除后为空且不是第一页，则回退一页
    if(result.value.items.length===1 && page.value>1)page.value--
    await load()
  }catch(e){ElMessage.error((e as Error).message)}finally{deleting.value=false}
}
function enterExamination(id:number){if(!openExaminationPage(Number(route.params.patientId),id))ElMessage.warning('浏览器阻止了新页面，请允许本站打开新标签页后重试')}
function backToCases(){if(!openWorkspacePage('/patients'))ElMessage.warning('未能打开病例中心，请允许本站打开新标签页后重试')}
watch(()=>route.params.patientId,()=>{page.value=1;void load()})
function refreshOnFocus(){if(!adding.value&&!editing.value&&!deleting.value&&!loading.value)void load()}
onMounted(()=>{void load();window.addEventListener('focus',refreshOnFocus)})
onBeforeUnmount(()=>window.removeEventListener('focus',refreshOnFocus))
</script>
<template>
  <div class="page-breadcrumb"><ElButton link @click="backToCases">病例中心</ElButton><ElIcon><ArrowRight /></ElIcon><span>患者详情</span></div>
  <div class="page-heading"><div><h1>患者详情</h1><p>患者基本资料与历次检查统一归档。</p></div><ElButton :icon="ArrowLeft" @click="backToCases">返回患者列表</ElButton></div>
  <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false"><template #default><ElButton link type="primary" @click="load">重新加载</ElButton></template></ElAlert>
  <ElSkeleton v-if="loading" :rows="6" animated class="content-panel skeleton-panel" />
  <template v-else-if="patient">
    <section class="content-panel patient-profile">
      <div class="patient-profile-title"><span class="profile-avatar"><ElIcon><User /></ElIcon></span><div><h2>{{ patient.name }}</h2><p>{{ patient.patient_number }} <span>·</span> {{ sexLabels[patient.sex] }} <span>·</span> {{ patient.age }} 岁</p></div><ElButton style="margin-left:auto" :disabled="recordReadonly" @click="editing=true">编辑资料</ElButton></div>
      <ElDescriptions :column="3"><ElDescriptionsItem label="联系电话">{{ patient.phone||'未填写' }}</ElDescriptionsItem><ElDescriptionsItem label="累计检查">{{ patient.exam_count }} 次</ElDescriptionsItem><ElDescriptionsItem label="最近检查">{{ patient.last_exam_date||'暂无检查' }}</ElDescriptionsItem><ElDescriptionsItem label="备注" :span="3">{{ patient.notes||'未填写' }}</ElDescriptionsItem></ElDescriptions>
    </section>
    <section class="content-panel examinations-panel" aria-label="历次检查">
      <div class="panel-title"><h2>历次检查 <span>{{ result.total }}</span></h2><div><ElButton :icon="RefreshRight" @click="load">刷新</ElButton><ElButton type="primary" :icon="Plus" :disabled="recordReadonly" @click="adding=true">新建检查</ElButton></div></div>
      <ElTable :data="result.items" row-key="id" class="case-table" empty-text="此患者暂无检查，请点击新建检查">
        <ElTableColumn prop="exam_number" label="检查编号" min-width="200" />
        <ElTableColumn prop="exam_date" label="检查日期" min-width="110" />
        <ElTableColumn label="状态" min-width="110"><template #default="{row}"><ElTag :type="statusType(row.status)" size="small">{{ row.workflow_status || statusText(row.status) }}</ElTag></template></ElTableColumn>
        <ElTableColumn prop="doctor" label="创建人" min-width="100" />
        <ElTableColumn prop="notes" label="检查说明" min-width="150" show-overflow-tooltip><template #default="{row}">{{ row.notes||'—' }}</template></ElTableColumn>
        <ElTableColumn label="操作" width="170" fixed="right"><template #default="{row}"><ElButton link type="primary" @click="enterExamination(row.id)">查看检查</ElButton><ElButton link type="danger" :disabled="recordReadonly||deleting" @click="removeExam(row)">删除</ElButton></template></ElTableColumn>
      </ElTable>
      <div class="table-footer"><span>共 {{ result.total }} 次检查</span><ElPagination v-model:current-page="page" :total="result.total" :page-size="10" layout="prev, pager, next" background @current-change="load" /></div>
    </section>
    <ExaminationFormDialog v-model="adding" :patient="patient" @saved="created" />
    <PatientFormDialog v-model="editing" :patient="patient" :disabled="recordReadonly" @saved="load" />
  </template>
</template>
