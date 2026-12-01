<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import type { AiDraft, ClinicalReport } from '../api/reports'
import { formatPatientAge } from '../utils/patientAge'

const props = defineProps<{patient: ClinicalReport['patient']; result?: AiDraft; canLocate: boolean; navigationTarget?: HTMLElement; scrollRoot?: HTMLElement}>()
const route = useRoute()
const sectionRoot = ref<HTMLElement>()
const active = ref(0)
const sections = computed(() => [
  {title:'基本信息', complete: !!props.patient.exam_number},
  {title:'AI 分析报告', complete: props.result?.probability_percent != null},
  {title:'靶点推荐列表', complete: props.result?.targets_status === 'ready'},
])
const completed = computed(() => sections.value.filter(section => section.complete).length)
const targets = computed(() => props.result?.display_mode === 'heatmap' ? props.result.targets ?? [] : props.result?.lesions ?? [])
const analysisTime = computed(() => {
  const time = props.result?.prediction_at
  if (!time) return ''
  const utc = /Z$|[+-]\d{2}:\d{2}$/.test(time) ? time : time + 'Z'
  return new Date(utc).toLocaleString('zh-CN', {hour12:false,timeZone:'Asia/Shanghai'})
})
let navigating = false
function select(index: number) {
  const section = sectionRoot.value?.querySelectorAll<HTMLElement>('section')[index]
  if (!section || !props.scrollRoot) return
  navigating = true
  active.value = index
  const root = props.scrollRoot
  const top = root.scrollTop + section.getBoundingClientRect().top - root.getBoundingClientRect().top - 24
  root.scrollTo({top:Math.max(0, top),behavior:'smooth'})
}
function trackSection() {
  if (navigating) return
  const root = props.scrollRoot
  if (!root || !sectionRoot.value) return
  const top = root.getBoundingClientRect().top + 32
  const chapters = [...sectionRoot.value.querySelectorAll<HTMLElement>('section')]
  active.value = chapters.reduce((index, section, candidate) =>
    section.getBoundingClientRect().top <= top ? candidate : index, 0)
}
watch(() => props.scrollRoot, (root, _, onCleanup) => {
  if (!root) return
  root.addEventListener('scroll', trackSection, {passive:true})
  const resumeTracking = () => {navigating = false;trackSection()}
  const manualEvents = ['wheel','touchstart','pointerdown','keydown'] as const
  manualEvents.forEach(event => root.addEventListener(event, resumeTracking, {passive:true}))
  const observer = new ResizeObserver(trackSection)
  if (sectionRoot.value) observer.observe(sectionRoot.value)
  onCleanup(() => {
    root.removeEventListener('scroll', trackSection)
    manualEvents.forEach(event => root.removeEventListener(event, resumeTracking))
    observer.disconnect()
  })
  trackSection()
}, {flush:'post',immediate:true})
</script>
<template>
  <div class="report-layout">
    <Teleport v-if="navigationTarget" :to="navigationTarget">
    <nav class="report-navigation" aria-label="报告章节">
      <div class="progress-title"><strong>报告进度</strong><span>{{ completed }}/{{ sections.length }}</span></div>
      <ol class="step-list">
        <li v-for="(section,index) in sections" :key="section.title" :class="{current:active===index}">
          <button :aria-current="active===index?'step':undefined" @click="select(index)">
            <span>{{ section.title }}</span>
            <small :aria-label="section.complete?'已完成':'待完成'">{{ section.complete?'✓':'○' }}</small>
          </button>
        </li>
      </ol>
    </nav>
    </Teleport>
    <div ref="sectionRoot" class="report-sections">
      <section data-index="0"><h2>基本信息</h2>
        <dl><div v-for="[label,value] in [['姓名',patient.name],['年龄',formatPatientAge(patient.age)],['病历号',patient.patient_number],['检查编号',patient.exam_number],['检查日期',patient.exam_date],['tPSA',patient.psa==null?'未提供':patient.psa+' ng/mL'],['f/tPSA',patient.ft_psa??'未提供']]" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div></dl>
      </section>
      <section data-index="1"><h2>AI 分析报告</h2>
        <p v-if="result?.probability_percent!=null">模型预测的前列腺癌概率 <strong>{{ result.probability_percent.toFixed(2) }}%</strong></p>
        <p v-else>待风险评估</p><small v-if="analysisTime">分析时间　{{ analysisTime }}</small>
      </section>
      <section data-index="2"><h2>靶点推荐列表 <small v-if="result?.targets_status==='ready'">{{ targets.length }} 个</small></h2>
        <p v-if="result?.targets_status!=='ready'">{{ result?.targets_status==='failed'?'靶点分析失败':'靶点分析尚未完成' }}</p>
        <p v-else-if="!targets.length">本次分析未生成靶点</p>
        <ElTable v-else :data="targets" size="small">
          <ElTableColumn label="编号" width="88"><template #default="{row}"><RouterLink v-if="canLocate" :to="{path:route.path.replace(/\/(report|archive)$/,'/analysis'),query:{target:row.id,heatmap:result?.evidence.hotspot_revision}}">{{ row.id }}</RouterLink><span v-else>{{ row.id }}</span></template></ElTableColumn>
          <ElTableColumn label="分析 MRI 层号"><template #default="{row}">{{ row.slice==null?'—':row.slice+1 }}</template></ElTableColumn>
          <ElTableColumn label="LPS 坐标（mm）" min-width="166"><template #default="{row}">{{ row.target_lps_mm.map((v:number)=>v.toFixed(1)).join(', ') }}</template></ElTableColumn>
          <ElTableColumn label="峰值摄取"><template #default="{row}">{{ row.peak_value.toFixed(2) }}</template></ElTableColumn>
        </ElTable>
      </section>
    </div>
  </div>
</template>
<style scoped>
.report-layout{min-width:0}
.report-navigation{padding:20px 12px 12px;background:#fff;border:1px solid #dfe6ed;border-radius:12px;box-shadow:0 12px 36px #223d5610}
.progress-title{display:flex;justify-content:space-between;align-items:center;padding:0 12px 16px;color:#243b53;font-size:14px}
.progress-title span{font-size:12px;color:#657b90;font-variant-numeric:tabular-nums}
.step-list{margin:0;padding:0;list-style:none}
.step-list li{margin-bottom:6px}
.step-list button{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;min-height:44px;padding:10px 14px;border:0;border-radius:5px;background:transparent;text-align:left;color:#41586f;cursor:pointer;font:inherit;font-size:13px}
.step-list button:hover{background:#eef3fa}
.step-list button:focus-visible{outline:2px solid #3172b5;outline-offset:2px}
.step-list small{color:#477ec1;font-size:13px}
.current button{background:#edf2ff;color:#225fba}
.report-sections section{scroll-margin-top:24px;padding:0 0 24px;margin-bottom:24px;border-bottom:1px solid #dce4ed}
.report-sections section:last-child{min-height:180px}
.report-sections h2{font-size:17px;margin:6px 0 16px}
.report-sections h2 small{font-size:12px;color:#60758b}
.report-sections dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(136px,1fr));gap:14px}
.report-sections dt{font-size:13px;color:#62778a}
.report-sections dd{margin:4px 0;color:#23384c}
.report-sections p strong{font-size:26px;margin-left:10px;color:#1e527e}
@media(max-width:760px){
  .report-navigation{padding:10px 12px}
  .progress-title{padding:4px 8px 8px}
  .step-list{display:flex;gap:6px}
  .step-list li{flex:1;min-width:0;margin:0}
  .step-list button{padding:8px;gap:6px;font-size:12px;min-height:40px}
}
</style>
