<script setup lang="ts">
import { ref,onMounted,onBeforeUnmount,computed } from 'vue'
import { useRoute,useRouter } from 'vue-router'
import { workflowApi,canEnterAnalysis,type Workflow } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'
import { formatPatientAge } from '../utils/patientAge'
import { ElMessage } from 'element-plus'
const steps = [
  { key: 'images', title: '影像导入与核查', path: '' },
  { key: 'analysis', title: '影像分析', path: '/analysis' },
  { key: 'report', title: '诊断报告', path: '/report' },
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
const demographics = computed(() => {
  const sex = state.value?.patient_sex
  const age = state.value?.clinical.age
  return [sex === 'male' ? '男性' : sex === 'female' ? '女性' : '', age == null ? '' : formatPatientAge(age)]
    .filter(Boolean).join(' · ')
})
const examItem = computed(() => {
  const modalities = state.value?.exam_modalities
  return modalities?.length ? '前列腺 ' + modalities.join(' + ') : '—'
})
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
function backToPatient(){void router.push(`/patients/${route.params.patientId}`).catch(()=>ElMessage.error('页面切换失败，请重试'))}
function backToCases(){void router.push('/patients').catch(()=>ElMessage.error('页面切换失败，请重试'))}
onMounted(()=>{if(state.value)emit('loaded',state.value);void poll()});onBeforeUnmount(()=>{stopped=true;if(timer)clearTimeout(timer)})
defineExpose({refresh})
</script>
<template>
  <div class="workflow-breadcrumb">
    <ElButton link @click="backToCases">病例中心</ElButton><span>›</span>
    <ElButton link @click="backToPatient">{{ state?.patient_name || '患者详情' }}</ElButton><span>›</span>
    <ElButton v-if="currentKey !== 'images'" link @click="router.push(base)">检查详情</ElButton>
    <span v-else>检查详情</span>
    <template v-if="currentKey !== 'images'"><span>›</span><span>{{ currentKey === 'analysis' ? '影像分析' : '诊断报告' }}</span></template>
  </div>
  <section class="workflow-header content-panel">
    <header class="exam-summary">
      <div class="exam-identity">
        <h1>{{ state?.patient_name || '检查详情' }}</h1>
        <span v-if="demographics" class="demographics">{{ demographics }}</span>
      </div>
      <dl class="exam-facts">
        <div><dt>检查编号</dt><dd>{{ state?.exam_number || '—' }}</dd></div>
        <div><dt>检查项目</dt><dd>{{ examItem }}</dd></div>
        <div><dt>检查日期</dt><dd>{{ state?.exam_date || '—' }}</dd></div>
      </dl>
      <ElButton class="back-to-patient" @click="backToPatient">返回患者详情</ElButton>
    </header>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <nav aria-label="检查流程">
      <button v-for="(card, index) in cards" :key="card.key" type="button"
        :class="{ current: currentKey === card.key, done: card.done }" :disabled="card.disabled"
        :aria-current="currentKey === card.key ? 'step' : undefined" :title="card.status"
        @click="router.push(base + card.path)">
        <span class="step-marker" aria-hidden="true">{{ card.done && currentKey !== card.key ? '✓' : index + 1 }}</span>
        <span>{{ card.title }}</span>
      </button>
    </nav>
  </section>
</template>

<style scoped>
.workflow-breadcrumb { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 18px; color: #667085; font-size: 13px; }
.workflow-breadcrumb .el-button { font-size: inherit; }
.workflow-header { container-type: inline-size; margin-bottom: 20px; border: 1px solid #c5d7e4; border-radius: 10px; background: white; color: #173955; }
.exam-summary { display: flex; align-items: center; flex-wrap: wrap; gap: 12px 18px; padding: 16px 20px; min-height: 60px; box-sizing: border-box; }
.exam-identity { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 14px; max-width: 100%; min-width: 0; }
h1 { margin: 0; font-size: 20px; font-weight: 700; line-height: 1.35; overflow-wrap: anywhere; }
.demographics { border-radius: 5px; padding: 4px 8px; background: #eaf1f6; color: #47647c; font-size: 12px; line-height: 1.4; }
.exam-facts { display: flex; flex: 1 1 360px; flex-wrap: wrap; align-items: baseline; gap: 6px 14px; min-width: 0; margin: 0; padding-left: 16px; border-left: 1px solid #d4e0ea; font-size: 13px; }
.exam-facts div { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px; max-width: 100%; }
dt { color: #587186; }
dd { margin: 0; font-weight: 600; overflow-wrap: anywhere; }
.back-to-patient { margin-left: auto; color: #145e9c; border-color: #aec7dd; }
nav { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; padding: 9px 14px; border-top: 1px solid #d4e0ea; }
nav button { display: flex; align-items: center; justify-content: center; gap: 9px; min-height: 40px; padding: 6px 8px; border: 1px solid #d3dfe9; border-radius: 5px; background: #f7f9fb; color: #526d82; font: inherit; font-size: 14px; line-height: 1.35; cursor: pointer; }
nav button:hover:enabled { border-color: #8baecc; background: #eef4f8; }
nav button.current { border-color: #5c9aff; background: #e8f1f7; color: #15558f; font-weight: 700; }
nav button:focus-visible { outline: 2px solid #256fbc; outline-offset: 2px; }
nav button:disabled { color: #81909d; background: #f8f9fa; cursor: not-allowed; }
.step-marker { display: inline-grid; place-items: center; flex: none; width: 21px; height: 21px; border-radius: 50%; background: #e4eaf0; color: #5b7183; font-size: 12px; font-weight: 700; }
.current .step-marker, .done .step-marker { background: #dff0ea; color: #137666; }
@container (max-width: 740px) {
  .exam-summary { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 10px; padding: 12px 14px; }
  .back-to-patient { grid-area: 1 / 2; }
  .exam-facts { grid-column: 1 / -1; padding: 0; border: 0; }
}
@container (max-width: 430px) {
  nav { gap: 4px; padding: 7px; }
  nav button { padding: 5px 3px; gap: 4px; font-size: 12px; }
  .step-marker { width: 17px; height: 17px; font-size: 11px; }
}
</style>

