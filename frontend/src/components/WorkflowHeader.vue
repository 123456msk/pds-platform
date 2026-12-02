<script setup lang="ts">
import { ref,onMounted,onBeforeUnmount,computed,watch } from 'vue'
import { useRoute,useRouter } from 'vue-router'
import { workflowApi,canEnterAnalysis,isOneClickActive,type Workflow } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'
import { ElMessage } from 'element-plus'
const steps = [
  { key: 'images', title: '影像导入与核查', description: '导入影像 · 核查序列', path: '' },
  { key: 'analysis', title: '影像分析', description: '前列腺分割 · 质心对齐 · 风险评估', path: '/analysis' },
  { key: 'report', title: '报告填写', description: '核对分析结果 · 编辑与导出报告', path: '/report' },
] as const
type StepKey = typeof steps[number]['key']
const props=defineProps<{current:StepKey | 'archive'}>(),emit=defineEmits<{loaded:[data:Workflow]}>()
const route=useRoute(),router=useRouter(),imports=useImagingImportsStore(),state=ref<Workflow>(),error=ref('')
const eid=Number(route.params.examinationId),base=`/patients/${route.params.patientId}/examinations/${eid}`
state.value=workflowApi.peek(eid)
const importing=computed(()=>imports.activeTasks.some(t=>t.examinationId===eid))
const currentKey = computed(() => props.current === 'archive' ? 'report' : props.current)
const cards = computed(() => steps.map(step => {
  const card = state.value?.cards.find(item => item.key === step.key)
  const status = importing.value ? '影像正在导入' : card?.status || '加载中'
  const disabled = !card?.enabled || (importing.value && step.key !== 'images')
    || (step.key === 'analysis' && !canEnterAnalysis(state.value, importing.value))
  return { ...step, status, disabled, done: status.startsWith('已') }
}))
let timer:ReturnType<typeof setTimeout>|undefined,stopped=false
let importTimer:ReturnType<typeof setTimeout>|undefined
let refreshGeneration=0
async function refresh(force=true){
  const generation=++refreshGeneration
  try{
    const value=await workflowApi.get(eid,force)
    if(!stopped&&generation===refreshGeneration){state.value=value;error.value='';emit('loaded',value)}
  }catch(e){if(!stopped&&generation===refreshGeneration)error.value=(e as Error).message}
}
async function poll(){
  const automatic = isOneClickActive(state.value?.one_click)
  const active = Object.values(state.value?.stages || {}).some(job => ['queued','running'].includes(job.status))
  if (automatic) {
    await refresh(false)
  } else if (active && state.value) {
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
  if(!stopped)timer=setTimeout(poll,automatic?1800:active?1000:4000)
}
function backToPatient(){void router.push(`/patients/${route.params.patientId}`).catch(()=>ElMessage.error('页面切换失败，请重试'))}
function backToCases(){void router.push('/patients').catch(()=>ElMessage.error('页面切换失败，请重试'))}
watch(()=>imports.examinationRevisions[eid],()=>{
  if(importTimer)clearTimeout(importTimer)
  importTimer=setTimeout(()=>{if(!stopped)void refresh()},150)
})
onMounted(()=>{if(state.value)emit('loaded',state.value);void poll()});onBeforeUnmount(()=>{stopped=true;refreshGeneration++;if(timer)clearTimeout(timer);if(importTimer)clearTimeout(importTimer)})
defineExpose({refresh})
</script>
<template>
  <div class="workflow-breadcrumb">
    <ElButton link @click="backToCases">病例中心</ElButton><span>›</span>
    <ElButton link @click="backToPatient">{{ state?.patient_name || '患者详情' }}</ElButton><span>›</span>
    <ElButton v-if="currentKey !== 'images'" link @click="router.push(base)">检查详情</ElButton>
    <span v-else>检查详情</span>
    <template v-if="currentKey !== 'images'"><span>›</span><span>{{ steps.find(step => step.key === currentKey)?.title }}</span></template>
  </div>
  <section class="workflow-header content-panel">
    <header class="exam-summary">
      <h1>{{ state?.patient_name || '检查详情' }}</h1>
      <ElButton class="back-to-patient" @click="backToPatient">返回患者详情</ElButton>
      <dl class="exam-facts">
        <div><dt>检查编号</dt><dd>{{ state?.exam_number || '—' }}</dd></div>
        <div><dt>检查项目</dt><dd>AI多模态前列腺癌诊断</dd></div>
      </dl>
    </header>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <nav aria-label="检查流程">
      <button v-for="(card, index) in cards" :key="card.key" type="button"
        :class="{ current: currentKey === card.key, done: card.done }" :disabled="card.disabled"
        :aria-current="currentKey === card.key ? 'step' : undefined" :title="card.status"
        @click="router.push(base + card.path)">
        <span class="step-marker" aria-hidden="true">{{ card.done && currentKey !== card.key ? '✓' : index + 1 }}</span>
        <span class="step-copy"><strong>{{ card.title }}</strong><small>{{ card.description }}</small></span>
      </button>
    </nav>
  </section>
</template>

<style scoped>
.workflow-breadcrumb { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 18px; color: #667085; font-size: 13px; }
.workflow-breadcrumb .el-button { font-size: inherit; }
.workflow-header { container-type: inline-size; margin-bottom: 20px; border: 1px solid #c5d7e4; border-radius: 10px; background: white; color: #173955; }
.exam-summary { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 8px 16px; padding: 16px 20px; }
h1 { margin: 0; font-size: 22px; font-weight: 700; line-height: 1.35; overflow-wrap: anywhere; }
.exam-facts { grid-column: 1 / -1; display: flex; flex-wrap: wrap; gap: 6px 10px; min-width: 0; margin: 0; font-size: 13px; }
.exam-facts div { display: flex; align-items: baseline; flex-wrap: wrap; gap: 3px 7px; max-width: 100%; box-sizing: border-box; padding: 4px 9px; border-radius: 5px; background: #f1f5f8; }
dt { color: #587186; }
dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.back-to-patient { margin-left: auto; color: #145e9c; border-color: #aec7dd; }
nav { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; padding: 12px 20px; border-top: 1px solid #d4e0ea; }
nav button { display: flex; align-items: center; gap: 12px; padding: 10px 16px; border: 1px solid #d3dfe9; border-radius: 8px; background: white; color: #304e64; text-align: left; font: inherit; font-size: 15px; line-height: 1.4; cursor: pointer; }
.step-copy { display: grid; gap: 2px; min-width: 0; }
.step-copy small { font-size: 12px; color: #526c80; }
nav button:hover:enabled { border-color: #8baecc; background: #eef4f8; }
nav button.current { border-color: #448bd0; background: #eff7ff; color: #15558f; }
nav button:focus-visible { outline: 2px solid #256fbc; outline-offset: 2px; }
nav button:disabled { color: #81909d; background: #f8f9fa; cursor: not-allowed; }
.step-marker { display: inline-grid; place-items: center; flex: none; width: 32px; height: 32px; border-radius: 8px; background: #edf2f6; color: #5b7183; font-weight: 700; }
.done .step-marker { background: #dff0ea; color: #137666; }
.current .step-marker { background: #176db2; color: white; }
@container (max-width: 660px) {
  .exam-summary { padding: 12px 14px; }
  nav { gap: 6px; padding: 9px 12px; }
  nav button { justify-content: center; min-height: 44px; padding: 6px; gap: 5px; font-size: 13px; }
  .step-copy small { display: none; }
  .step-marker { width: 22px; height: 22px; border-radius: 5px; }
}
@container (max-width: 430px) {
  nav { gap: 4px; padding: 7px; }
  nav button { flex-direction: column; padding: 5px 2px; text-align: center; font-size: 12px; }
}
</style>

