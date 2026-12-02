<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import type { AiDraft, ClinicalReport, ReportContent } from '../api/reports'
import { formatPatientAge } from '../utils/patientAge'

const props = defineProps<{
  patient: ClinicalReport['patient']
  document: ReportContent
  result?: AiDraft
  audience: 'doctor' | 'patient'
  confirmed: boolean
  canLocate: boolean
  navigationTarget?: HTMLElement
  scrollRoot?: HTMLElement
}>()
const route = useRoute()
const sectionRoot = ref<HTMLElement>()
const active = ref(0)
const sections = computed(() => [
  {title:'基本信息', complete: !!props.patient.exam_number},
  {title:'风险评估', complete: props.result?.probability_percent != null},
  {title:'PSMA 摄取与靶点', complete: props.result?.targets_status === 'ready'},
  {title:'医生意见', complete: props.confirmed},
])
const completed = computed(() => sections.value.filter(section => section.complete).length)
const targets = computed(() => props.result?.display_mode === 'heatmap' ? props.result.targets ?? [] : props.result?.lesions ?? [])
const patientFacts = computed(() => {
  const p = props.patient
  const sex = p.sex === 'male' ? '男' : p.sex === 'female' ? '女' : '未记录'
  return [
    ['患者', p.name], ['性别 / 年龄', sex + ' / ' + formatPatientAge(p.age)],
    ['检查项目', props.document.examination_item || '未填写'], ['检查日期', p.exam_date],
    ['tPSA', p.psa == null ? '未提供' : p.psa + ' ng/mL'], ['f/tPSA', p.ft_psa ?? '未提供'],
    ['病历号', props.document.record_number || p.patient_number], ['检查编号', p.exam_number],
  ]
})
const imageFailed = ref(false)
const previewUrl = computed(() => {
  const map = props.result?.heatmap
  if (!props.canLocate || !map?.revision || !Number.isInteger(map.default_slice)) return ''
  const query = new URLSearchParams({ revision: map.revision, markers: 'false' })
  return `/api/examinations/${route.params.examinationId}/hotspots/preview/${map.default_slice}?${query}`
})
watch(previewUrl, () => { imageFailed.value = false })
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
      <section data-index="0" aria-label="基本信息">
        <dl class="patient-facts"><div v-for="[label,value] in patientFacts" :key="label"><dt>{{ label }}</dt><dd>{{ value }}</dd></div></dl>
      </section>
      <section data-index="1"><h2>风险评估</h2>
        <p v-if="result?.probability_percent!=null">模型预测的前列腺癌概率为 <strong>{{ result.probability_percent.toFixed(2) }}%</strong></p>
        <p v-else>待风险评估</p><small v-if="analysisTime">分析时间　{{ analysisTime }}</small>
        <template v-if="audience==='doctor' && document.technique"><h3>检查方法</h3><p>{{ document.technique }}</p></template>
        <template v-if="audience==='doctor' && (document.findings || result?.suggestions?.findings)"><h3>影像所见</h3><p>{{ document.findings || result?.suggestions?.findings }}</p></template>
      </section>
      <section data-index="2"><h2>PSMA 摄取与靶点 <small v-if="result?.targets_status==='ready'">{{ targets.length }} 个靶点</small></h2>
        <p v-if="result?.targets_status!=='ready'">{{ result?.targets_status==='failed'?'靶点分析失败':'靶点分析尚未完成' }}</p>
        <p v-else-if="!targets.length">本次分析未生成靶点</p>
        <p v-else-if="audience==='patient'">本次影像标记了 {{ targets.length }} 个候选高摄取区域，供医生结合其他检查复核。</p>
        <ElTable v-else :data="targets" size="small" aria-label="靶点推荐列表">
          <ElTableColumn label="编号" width="88"><template #default="{row}"><RouterLink v-if="canLocate" :to="{path:route.path.replace(/\/(report|archive)$/,'/analysis'),query:{target:row.id,heatmap:result?.evidence.hotspot_revision}}">{{ row.id }}</RouterLink><span v-else>{{ row.id }}</span></template></ElTableColumn>
          <ElTableColumn label="分析 MRI 层号"><template #default="{row}">{{ row.slice==null?'—':row.slice+1 }}</template></ElTableColumn>
          <ElTableColumn label="LPS 坐标（mm）" min-width="166"><template #default="{row}">{{ row.target_lps_mm.map((v:number)=>v.toFixed(1)).join(', ') }}</template></ElTableColumn>
          <ElTableColumn label="峰值摄取"><template #default="{row}">{{ row.peak_value.toFixed(2) }}</template></ElTableColumn>
        </ElTable>
        <details v-if="previewUrl" class="map-details">
          <summary>查看 PSMA 摄取热图</summary>
          <figure v-if="!imageFailed" class="map-preview">
            <img :src="previewUrl" loading="lazy" alt="本次报告引用的 PSMA 摄取热图" @error="imageFailed = true">
            <figcaption>MRI 第 {{ result!.heatmap!.default_slice + 1 }} 层</figcaption>
          </figure>
          <p v-else>热图预览暂不可用。</p>
        </details>
      </section>
      <section data-index="3"><h2>医生意见</h2><slot name="opinion" /></section>
    </div>
  </div>
</template>
<style scoped>
.report-layout{min-width:0}
.report-navigation{padding:18px 12px 10px;background:#fff;border:1px solid #cddde8;border-radius:8px}
.progress-title{display:flex;justify-content:space-between;align-items:center;padding:0 12px 16px;color:#243b53;font-size:14px}
.progress-title span{font-size:12px;color:#657b90;font-variant-numeric:tabular-nums}
.step-list{margin:0;padding:0;list-style:none}
.step-list li{margin-bottom:6px}
.step-list button{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;min-height:44px;padding:10px 14px;border:0;border-radius:5px;background:transparent;text-align:left;color:#41586f;cursor:pointer;font:inherit;font-size:13px}
.step-list button:hover{background:#eef3fa}
.step-list button:focus-visible{outline:2px solid #3172b5;outline-offset:2px}
.step-list small{color:#477ec1;font-size:13px}
.current button{background:#edf2ff;color:#225fba}
.report-sections section { scroll-margin-top: 24px; padding: 14px 0; border-bottom: 1px solid #d3e0e9; }
.report-sections section:last-child { padding-bottom: 0; border: 0; }
.report-sections h2, .report-sections h3 { color: #1d405b; font-size: 16px; margin: 0 0 8px; }
.report-sections h2 { display: flex; align-items: baseline; justify-content: space-between; flex-wrap: wrap; gap: 4px 12px; }
.report-sections h3 { margin-top: 12px; }
.report-sections h2 small, .report-sections section > small { color: #567186; font-size: 12px; font-weight: 400; }
.patient-facts { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px 26px; margin: 0; }
.patient-facts > div { display: grid; grid-template-columns: 6em minmax(0, 1fr); align-items: baseline; gap: 6px; }
.patient-facts dt { font-size: 13px; color: #526d81; }
.patient-facts dd { margin: 0; color: #203f58; font-size: 14px; overflow-wrap: anywhere; }
.report-sections p { margin: 4px 0; line-height: 1.75; font-size: 14px; color: #2b455b; white-space: pre-wrap; overflow-wrap: anywhere; }
.report-sections p strong { color: #174d78; font-variant-numeric: tabular-nums; }
.report-sections :deep(.el-table) { --el-table-header-bg-color: #f1f5f8; --el-table-header-text-color: #47637a; --el-table-border-color: #d8e3ea; }
.map-details { margin-top: 9px; color: #365f80; font-size: 13px; }
.map-details summary { cursor: pointer; width: fit-content; }
.map-preview{display:inline-flex;flex-direction:column;gap:6px;margin:8px 0 0;max-width:100%;color:#50677a;font-size:12px}
.map-preview img{width:192px;height:144px;max-width:100%;object-fit:contain;border-radius:6px;background:#101923}
@media(max-width:900px){
  .report-navigation{padding:10px 12px}
  .progress-title{padding:4px 8px 8px}
  .step-list{display:flex;gap:6px;flex-wrap:wrap}
  .step-list li{flex:1;min-width:0;margin:0}
  .step-list button{padding:8px;gap:6px;font-size:12px;min-height:40px}
}
@media (max-width: 640px) {
  .patient-facts { grid-template-columns: minmax(0,1fr); }
  .step-list { display: grid; grid-template-columns: repeat(2, minmax(0,1fr)); }
}
</style>
