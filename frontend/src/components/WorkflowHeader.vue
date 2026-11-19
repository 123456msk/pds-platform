<script setup lang="ts">
import { ref,onMounted,onBeforeUnmount,computed } from 'vue'
import { useRoute,useRouter } from 'vue-router'
import { workflowApi,canEnterAnalysis,type Workflow } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'
import { openPatientPage } from '../utils/detailTabs'
import { openWorkspacePage } from '../utils/workspaceTabs'
import { ElMessage } from 'element-plus'
const props=defineProps<{current:string}>(),emit=defineEmits<{loaded:[data:Workflow]}>()
const route=useRoute(),router=useRouter(),imports=useImagingImportsStore(),state=ref<Workflow>(),error=ref('')
const eid=Number(route.params.examinationId),base=`/patients/${route.params.patientId}/examinations/${eid}`
state.value=workflowApi.peek(eid)
const cards=computed(()=>state.value?.cards??[
  {key:'images',title:'影像导入与核查',status:'加载中',enabled:false},
  {key:'analysis',title:'影像分析',status:'加载中',enabled:false},
  {key:'report',title:'诊断报告',status:'加载中',enabled:false},
  {key:'archive',title:'归档',status:'加载中',enabled:false},
])
function cardStatus(card: Workflow['cards'][number]){return card.key==='report'&&card.status.includes('草稿')?'待完成':card.status}
const importing=computed(()=>imports.activeTasks.some(t=>t.examinationId===eid))
let timer:ReturnType<typeof setTimeout>|undefined,stopped=false
let refreshGeneration=0
async function refresh(force=true){
  const generation=++refreshGeneration
  try{
    const value=await workflowApi.get(eid,force)
    if(!stopped&&generation===refreshGeneration){state.value=value;error.value='';emit('loaded',value)}
  }catch(e){if(!stopped&&generation===refreshGeneration)error.value=(e as Error).message}
}
async function poll(){
  const active = Object.values(state.value?.stages || {}).some(job => ['queued','running'].includes(job.status))
  if (active && state.value) {
    try {
      const updates = await workflowApi.status(eid)
      if (stopped) return
      let changed = false
      const byId = new Map(updates.jobs.map(job => [job.id, job]))
      for (const job of Object.values(state.value.stages)) {
        const update = byId.get(job.id)
        if (!update || update.status !== job.status) changed = true
        else Object.assign(job, update)
      }
      if (changed) await refresh()
      else emit('loaded', state.value)
    } catch { await refresh() }
  } else await refresh(false)
  if(!stopped)timer=setTimeout(poll,active?1000:4000)
}
function go(key:string){router.push(base+({images:'',analysis:'/analysis',report:'/report',archive:'/archive'}[key]||''))}
function backToPatient(){if(!openPatientPage(Number(route.params.patientId)))ElMessage.warning('浏览器阻止了新页面，请允许本站打开新标签页后重试')}
function backToCases(){if(!openWorkspacePage('/patients'))ElMessage.warning('未能打开病例中心，请允许本站打开新标签页后重试')}
onMounted(()=>{if(state.value)emit('loaded',state.value);void poll()});onBeforeUnmount(()=>{stopped=true;if(timer)clearTimeout(timer)})
defineExpose({refresh})
</script>
<template><div class="workflow-breadcrumb"><ElButton link @click="backToCases">病例中心</ElButton><span>›</span><ElButton link @click="backToPatient()">{{state?.patient_name || '患者详情'}}</ElButton><span>›</span><ElButton v-if="props.current!=='images'" link @click="go('images')">检查详情</ElButton><span v-else>检查详情</span><template v-if="props.current!=='images'"><span>›</span><span>{{props.current==='analysis'?'影像分析':props.current==='report'?'诊断报告':'归档'}}</span></template></div><section class="workflow-header content-panel"><header><div><h1>{{state?.patient_name || '检查'}} <span>{{state?.exam_number}}</span></h1><p>检查流程 · {{importing?'影像正在导入':state?.status_label || '加载中'}}</p></div><ElButton @click="backToPatient()">返回患者详情</ElButton></header><ElAlert v-if="error" :title="error" type="error" :closable="false"/><nav aria-label="检查流程"><button v-for="(card,index) in cards" :key="card.key" :class="{current:props.current===card.key,done:card.status.startsWith('已')}" :disabled="!card.enabled || (importing && card.key!=='images') || (card.key==='analysis' && !canEnterAnalysis(state,importing))" :aria-current="props.current===card.key?'page':undefined" @click="go(card.key)"><b>{{card.status.startsWith('已')?'✓':index+1}}</b><div><strong>{{card.title}}</strong><small>{{importing && card.key==='images'?'后台处理中':cardStatus(card)}}</small></div></button></nav></section></template>
<style scoped>.workflow-breadcrumb{display:flex;align-items:center;gap:10px;margin-bottom:18px;color:#667085;font-size:13px}.workflow-breadcrumb .el-button{font-size:13px;}.workflow-header{padding:24px;margin-bottom:20px}header{display:flex;align-items:center;justify-content:space-between;gap:20px;margin-bottom:22px}h1{font-size:21px;margin:0}h1 span{font-size:14px;color:#7b8a9c;margin-left:16px;font-weight:400}p{color:#8390a2;font-size:13px;margin-bottom:0}nav{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}nav button{display:flex;align-items:center;gap:14px;text-align:left;padding:18px;border:1px solid #dce3ed;border-radius:9px;background:#fafbfd;color:#334155;cursor:pointer}nav button.current{border:2px solid #2467b2;background:#eff6ff;padding:17px}nav button:disabled{cursor:not-allowed;opacity:.55}nav button.done b{color:#16856b;border-color:#16856b}b{border:1px solid #a8b3c2;border-radius:50%;width:28px;height:28px;display:grid;place-items:center}strong{font-size:15px}small{display:block;color:#7b8a9c;margin-top:7px}@media(max-width:800px){nav{grid-template-columns:repeat(2,1fr)}header{align-items:flex-start}h1 span{display:block;margin:8px 0 0}}</style>

