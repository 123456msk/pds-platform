<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { onBeforeRouteLeave } from 'vue-router'
import { ElMessage, type UploadFile } from 'element-plus'
import { Download, UploadFilled } from '@element-plus/icons-vue'
import { doctorsApi } from '../api/doctors'
import type { DoctorImportPreview, DoctorImportRow } from '../types'
import type { DoctorCsvBatch } from '../utils/doctorCsv'
const visible=defineModel<boolean>({default:false}),emit=defineEmits<{saved:[]}>()
const filename=ref(''),preview=ref<DoctorImportPreview|null>(null),error=ref('')
const validating=ref(false),importing=ref(false),stopping=ref(false),finished=ref(false)
const batches=ref<DoctorCsvBatch[]>([]),processed=ref(0),created=ref(0),failed=ref(0),page=ref(1)
const results=ref<DoctorImportRow[]>([])
const busy=computed(()=>validating.value||importing.value)
const tableRows=computed(()=>(finished.value?results.value:preview.value?.rows||[]).slice((page.value-1)*50,page.value*50))
const rowTotal=computed(()=>finished.value?results.value.length:preview.value?.total||0)
const percent=computed(()=>preview.value?.total?Math.round(processed.value/preview.value.total*100):0)
let worker:Worker|undefined,disposed=false
function clear(){worker?.terminate();worker=undefined;batches.value=[];preview.value=null;filename.value='';error.value='';results.value=[];processed.value=created.value=failed.value=0;page.value=1;finished.value=stopping.value=false}
watch(visible,value=>{if(value)clear()})
function template(){
  const blob=new Blob(['\uFEFF账号,姓名,科室,初始密码\r\ndoctor001,医生姓名示例,泌尿外科,123456\r\n'],{type:'text/csv;charset=utf-8'})
  const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='医生账号导入模板.csv';link.click();window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}
async function split(content:string):Promise<DoctorCsvBatch[]>{
  worker=new Worker(new URL('../utils/doctorCsv.worker.ts',import.meta.url),{type:'module'})
  const running=worker
  try{return await new Promise((resolve,reject)=>{running.onmessage=event=>event.data.error?reject(new Error(event.data.error)):resolve(event.data.batches);running.onerror=()=>reject(new Error('无法整理 CSV 批次，请重新选择文件'));running.postMessage(content)})}
  finally{running.terminate();if(worker===running)worker=undefined}
}
async function fileChanged(file:UploadFile){
  if(busy.value||!file.raw)return
  clear();filename.value=file.name
  if(!file.name.toLowerCase().endsWith('.csv')){error.value='请选择 UTF-8 编码的 CSV 文件';return}
  if(file.raw.size>10*1024*1024){error.value='CSV 文件不能超过 10 MiB';return}
  validating.value=true
  try{
    const data=new TextDecoder('utf-8',{fatal:true}).decode(await file.raw.arrayBuffer())
    const checked=await doctorsApi.preview(data)
    const parts=await split(data)
    if(parts.reduce((sum,batch)=>sum+batch.row_count,0)!==checked.total)throw new Error('CSV 行数校验不一致，请重新另存为 UTF-8 CSV')
    if(!disposed){preview.value=checked;batches.value=parts}
  }catch(e){if(!disposed)error.value=e instanceof TypeError?'文件编码不正确，请另存为 UTF-8 CSV 后重试':(e as Error).message}
  finally{validating.value=false}
}
async function submit(){
  if(busy.value||!preview.value||!preview.value.valid_count||finished.value)return
  importing.value=true;stopping.value=false;error.value='';results.value=[];processed.value=created.value=failed.value=0;page.value=1
  try{
    for(const batch of batches.value){
      if(stopping.value||disposed)break
      try{
        const result=await doctorsApi.import(batch)
        results.value.push(...result.rows);created.value+=result.created_count;failed.value+=result.failed_count;processed.value+=result.rows.length
      }catch(e){error.value=`${(e as Error).message}。当前批结果未确认，已完成批次保留；请重新选择文件校验后再导入剩余账号。`;break}
    }
    finished.value=true
    if(created.value){emit('saved');ElMessage.success(`已创建 ${created.value} 个医生账号，首次登录需修改密码`)}
  }finally{importing.value=false;batches.value=[]}
}
function downloadErrors(){
  const bad=results.value.filter(row=>!row.created),quote=(value:unknown)=>'"'+String(value).replace(/"/g,'""')+'"'
  const text='\uFEFF行号,账号,姓名,科室,错误\r\n'+bad.map(row=>[row.row_number,row.username,row.display_name,row.department,row.errors.join('；')].map(quote).join(',')).join('\r\n')
  const url=URL.createObjectURL(new Blob([text],{type:'text/csv;charset=utf-8'})),link=document.createElement('a');link.href=url;link.download='医生导入错误行.csv';link.click();window.setTimeout(()=>URL.revokeObjectURL(url),1000)
}
function beforeUnload(event:BeforeUnloadEvent){if(importing.value){event.preventDefault();event.returnValue=''}}
window.addEventListener('beforeunload',beforeUnload)
onBeforeRouteLeave(()=>{if(busy.value){ElMessage.warning('请先等待校验结束，或停止导入后再离开');return false}return true})
onBeforeUnmount(()=>{disposed=true;stopping.value=true;worker?.terminate();window.removeEventListener('beforeunload',beforeUnload)})
</script>
<template>
  <ElDialog v-model="visible" title="批量导入医生" width="860px" class="business-dialog" destroy-on-close :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy" @closed="clear">
    <ElSteps :active="finished?3:importing?2:preview?1:0" simple class="import-steps"><ElStep title="选择文件" /><ElStep title="校验数据" /><ElStep title="分批导入" /></ElSteps>
    <div class="import-instructions"><p>按模板填写账号、姓名、科室和初始密码。每个文件最多 5000 位医生、不超过 10 MiB，按每批 50 位依次导入。</p><ElButton :icon="Download" @click="template">下载 CSV 模板</ElButton></div>
    <ElUpload drag accept=".csv" :auto-upload="false" :show-file-list="false" :disabled="busy" :on-change="fileChanged"><ElIcon class="import-upload-icon"><UploadFilled /></ElIcon><div>将 CSV 文件拖到此处，或<span class="import-upload-link">点击选择文件</span></div><template #tip><div class="import-tip">请使用 UTF-8 CSV；初始密码为 6–128 位。</div></template></ElUpload>
    <p v-if="filename" class="import-filename">已选择：{{ filename }}</p>
    <div v-if="validating" class="import-loading"><ElSkeleton :rows="2" animated /><p>正在校验文件与重复账号…</p></div>
    <template v-if="preview">
      <ElAlert v-if="!finished" :type="preview.invalid_count?'warning':'success'" :title="`共 ${preview.total} 行，校验通过 ${preview.valid_count} 行，需修改 ${preview.invalid_count} 行。导入时跳过错误行，每批提交前再次校验。`" show-icon :closable="false" class="detail-note" />
      <div v-if="importing||finished" class="detail-note"><ElProgress :percentage="percent" /><p class="import-tip">已处理 {{ processed }} / {{ preview.total }} 行：创建 {{ created }}，错误 {{ failed }}，未处理 {{ preview.total-processed }}。{{ stopping?'停止请求已收到，当前批完成后停止。':'' }}</p></div>
      <ElAlert v-if="finished" :type="failed||processed<preview.total?'warning':'success'" :title="`导入${processed<preview.total?'已停止':'已完成'}：已创建 ${created} 个账号，${failed} 行错误，${preview.total-processed} 行未处理。已创建账号保留。`" show-icon :closable="false" class="detail-note" />
      <ElTable :data="tableRows" height="280" class="case-table detail-note" row-key="row_number"><ElTableColumn prop="row_number" label="CSV 行号" width="90" /><ElTableColumn prop="username" label="账号" min-width="120" /><ElTableColumn prop="display_name" label="姓名" min-width="100" /><ElTableColumn prop="department" label="科室" min-width="110" /><ElTableColumn label="结果" min-width="230"><template #default="{row}"><ElTag v-if="row.created" type="success">已创建</ElTag><ElTag v-else-if="row.valid" type="info">校验通过</ElTag><span v-else class="import-error-text">{{ row.errors.join('；') }}</span></template></ElTableColumn></ElTable>
      <div class="table-footer"><ElButton v-if="finished&&failed" link type="primary" @click="downloadErrors">下载错误行</ElButton><ElPagination v-model:current-page="page" :total="rowTotal" :page-size="50" layout="total, prev, pager, next" /></div>
    </template>
    <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false" class="detail-note" />
    <p class="import-tip detail-note">仅创建医生角色；所有账号首次登录必须修改初始密码。预览和结果均不显示密码。停止或中断后，已完成批次保留。</p>
    <template #footer><ElButton v-if="importing" :disabled="stopping" @click="stopping=true">{{ stopping?'正在停止':'停止后续批次' }}</ElButton><ElButton v-else :disabled="busy" @click="visible=false">{{ finished?'关闭':'取消' }}</ElButton><ElButton v-if="!finished" type="primary" :loading="busy" :disabled="!preview||!preview.valid_count" @click="submit">{{ importing?'正在分批导入':'确认导入有效行' }}</ElButton></template>
  </ElDialog>
</template>
