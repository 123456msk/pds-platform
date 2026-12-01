<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowRight, Download, Upload, Lock, Plus, RefreshRight, Search } from '@element-plus/icons-vue'
import { patientsApi } from '../api/patients'
import { useAuthStore } from '../stores/auth'
import PatientFormDialog from '../components/PatientFormDialog.vue'
import { formatPatientAge } from '../utils/patientAge'
import CaseTransferDialog from '../components/CaseTransferDialog.vue'
import type { Page, PatientRecord } from '../types'
const auth=useAuthStore()
const router=useRouter()
const query=ref(''), searchText=ref(''), page=ref(1), loading=ref(false), error=ref(''), adding=ref(false)
const result=ref<Page<PatientRecord>>({items:[],total:0})
const deleting=ref<number|null>(null)
const transferVisible=ref(false), transferMode=ref<'import'|'export'>('import'), selectedPatients=ref<PatientRecord[]>([])
function openTransfer(mode:'import'|'export'){transferMode.value=mode;transferVisible.value=true}
const sexLabels={male:'男',female:'女',unknown:'未填写'}
let version=0
async function load(){const current=++version;loading.value=true;error.value='';try{const data=await patientsApi.list(query.value,page.value);if(current===version)result.value=data}catch(e){if(current===version)error.value=(e as Error).message}finally{if(current===version)loading.value=false}}
function search(){query.value=searchText.value.trim();page.value=1;void load()}
function saved(){void load()}
function enterPatient(id:number){void router.push(`/patients/${id}`)}
async function removePatient(row:PatientRecord){
  if(deleting.value!==null)return
  deleting.value=row.id
  try{
    const preview=await patientsApi.deletionPreview(row.id)
    if(preview.blocked){ElMessage.warning('患者仍有导入或分析任务，请等待任务结束后删除');return}
    const count=preview.counts
    try{await ElMessageBox.confirm(`删除患者「${row.name}（${row.patient_number}）」及其 ${count.examinations} 次检查、${count.series} 个序列、${count.files} 个影像文件、${count.analyses} 条分析和 ${count.reports} 份报告？删除后不可恢复。`, '删除患者及全部检查', {type:'warning',confirmButtonText:'删除全部',cancelButtonText:'取消',confirmButtonClass:'el-button--danger'})}catch{return}
    const deleted=await patientsApi.remove(row.id,preview)
    if(deleted.disk_cleaned)ElMessage.success('患者及全部检查已删除')
    else ElMessage.warning('患者记录已删除，部分磁盘文件未清理，请联系管理员')
    if(result.value.items.length===1&&page.value>1)page.value--
    await load()
  }catch(e){ElMessage.error((e as Error).message)}finally{deleting.value=null}
}
function refreshOnFocus(){if(!adding.value&&deleting.value===null&&!loading.value)void load()}
onMounted(()=>{void load();window.addEventListener('focus',refreshOnFocus)})
onBeforeUnmount(()=>window.removeEventListener('focus',refreshOnFocus))
</script>
<template>
  <div class="page-breadcrumb">工作空间 <ElIcon><ArrowRight /></ElIcon><span>病例中心</span></div>
  <div class="page-heading"><div><h1>病例中心</h1><p>按患者管理档案，进入患者查看历次检查或新建检查。</p></div><div class="heading-actions"><ElButton :icon="RefreshRight" :loading="loading" @click="load">刷新</ElButton><ElButton :icon="Upload" @click="openTransfer('import')">批量导入</ElButton><ElButton :icon="Download" :disabled="!selectedPatients.length" @click="openTransfer('export')">导出所选 {{ selectedPatients.length || '' }}</ElButton><ElButton type="primary" :icon="Plus" @click="adding=true">添加患者</ElButton></div></div>
  <ElAlert v-if="auth.showDemoHints" title="开发演示：当前数据库包含虚构患者和检查记录。" type="warning" show-icon :closable="false" class="page-alert" />
  <section class="content-panel" aria-label="患者列表">
    <div class="panel-title"><h2>患者列表 <span>{{ result.total }}</span></h2><span class="muted-text">每位患者独立归档 · 支持多次检查</span></div>
    <div class="table-filters patient-filters"><ElForm inline @submit.prevent="search"><ElFormItem><ElInput v-model="searchText" placeholder="搜索患者姓名 / 患者编号" :prefix-icon="Search" :maxlength="80" clearable aria-label="搜索患者" @clear="search" /></ElFormItem><ElFormItem><ElButton type="primary" native-type="submit" :loading="loading">查询</ElButton><ElButton @click="searchText='';search()">重置</ElButton></ElFormItem></ElForm></div>
    <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false"><template #default><ElButton link type="primary" @click="load">重新加载</ElButton></template></ElAlert>
    <ElTable v-else :data="result.items" v-loading="loading" row-key="id" class="case-table" :empty-text="query?'未找到匹配患者，请调整查询条件':'暂无患者，请点击添加患者'" @selection-change="(rows:PatientRecord[])=>selectedPatients=rows">
      <ElTableColumn type="selection" width="45" reserve-selection />
      <ElTableColumn prop="patient_number" label="患者编号" min-width="160"><template #default="{row}"><ElButton link type="primary" @click="enterPatient(row.id)">{{ row.patient_number }}</ElButton></template></ElTableColumn>
      <ElTableColumn prop="name" label="姓名" min-width="100" />
      <ElTableColumn label="性别" width="90"><template #default="{row}">{{ sexLabels[row.sex as keyof typeof sexLabels] }}</template></ElTableColumn>
      <ElTableColumn label="年龄" width="85"><template #default="{row}">{{ formatPatientAge(row.age) }}</template></ElTableColumn>
      <ElTableColumn label="联系电话" min-width="130"><template #default="{row}">{{ row.phone||'—' }}</template></ElTableColumn>
      <ElTableColumn label="检查次数" width="100"><template #default="{row}">{{ row.exam_count }} 次</template></ElTableColumn>
      <ElTableColumn label="最近检查" min-width="120"><template #default="{row}">{{ row.last_exam_date||'暂无检查' }}</template></ElTableColumn>
      <ElTableColumn label="操作" width="170" fixed="right"><template #default="{row}"><ElButton link type="primary" @click="enterPatient(row.id)">进入患者</ElButton><ElButton link type="danger" :disabled="deleting!==null" :loading="deleting===row.id" @click="removePatient(row)">删除</ElButton></template></ElTableColumn>
    </ElTable>
    <div class="table-footer"><span>共 {{ result.total }} 位患者</span><ElPagination v-model:current-page="page" :total="result.total" :page-size="10" layout="prev, pager, next" background @current-change="load" /></div>
  </section>
  <p class="workspace-note"><ElIcon><Lock /></ElIcon>患者数据仅限授权诊疗使用，请遵守院内数据管理要求。</p>
  <PatientFormDialog v-model="adding" @saved="saved" />
  <CaseTransferDialog v-model="transferVisible" :mode="transferMode" :patient-ids="selectedPatients.map(patient=>patient.id)" @changed="load" />
</template>
