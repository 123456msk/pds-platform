<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ArrowRight, FolderOpened, Monitor, RefreshRight } from '@element-plus/icons-vue'
import { statisticsApi, type Statistics } from '../api/statistics'
import { openWorkspacePage } from '../utils/workspaceTabs'
import { subscribeStatisticsUpdates } from '../utils/statisticsUpdates'

const data = ref<Statistics>(), loading = ref(false), error = ref(''), dates = ref<[string, string] | null>(null)
const router = useRouter()
const cards = computed(() => data.value ? [
  { label: '患者数', value: data.value.counts.total_patients, hint: '所选日期内有检查的患者' },
  { label: '检查数', value: data.value.counts.total_examinations, hint: '按检查日期统计' },
  { label: '完成分析例数', value: data.value.counts.completed, hint: '分割与对齐已确认，风险评估已完成，每次检查计一例' },
  { label: '待处理例数', value: data.value.counts.pending + data.value.counts.running + data.value.counts.failed, hint: `执行中 ${data.value.counts.running} · 失败 ${data.value.counts.failed}` },
] : [])
const riskRows = computed(() => data.value ? [
  { key: 'low' as const, label: '低风险', color: '#2b9b88' },
  { key: 'medium' as const, label: '中风险', color: '#d4a33c' },
  { key: 'high' as const, label: '高风险', color: '#d57575' },
  { key: 'unknown' as const, label: '待评估', color: '#a3afbd' },
].map(row => ({ ...row, count: data.value!.risk_distribution[row.key] })) : [])
const trend = computed(() => {
  const groups = new Map<string, { date: string; examinations: number; completed: number }>()
  const source = data.value?.trend || []
  const monthly = source.length > 45
  for (const day of source) {
    const key = monthly ? day.date.slice(0, 7) : day.date
    const entry = groups.get(key) || { date: key, examinations: 0, completed: 0 }
    entry.examinations += day.examinations; entry.completed += day.completed; groups.set(key, entry)
  }
  return [...groups.values()]
})
const trendMax = computed(() => Math.max(1, ...trend.value.map(day => day.examinations)))
let generation = 0
async function load() {
  const token = ++generation; loading.value = true; error.value = ''
  try { const result = await statisticsApi.get(dates.value?.[0], dates.value?.[1]); if (token === generation) data.value = result }
  catch (cause) { if (token === generation) { error.value = (cause as Error).message; data.value = undefined } }
  finally { if (token === generation) loading.value = false }
}
function preset(days: number) {
  if (!days) dates.value = null
  else {
    const end = new Date(), start = new Date(); start.setDate(end.getDate() - days + 1)
    const format = (value: Date) => `${value.getFullYear()}-${String(value.getMonth() + 1).padStart(2, '0')}-${String(value.getDate()).padStart(2, '0')}`
    dates.value = [format(start), format(end)]
  }
  void load()
}
function open(path: string) {
  if (path === '/patients') {
    void router.push(path).catch(() => ElMessage.error('页面切换失败，请重试'))
    return
  }
  if (!openWorkspacePage(path)) ElMessage.warning('未能打开页面，请允许本站打开新标签页')
}
function refreshOnFocus() { if (!loading.value) void load() }
function refreshOnVisible() { if (document.visibilityState === 'visible') refreshOnFocus() }
let unsubscribe: (() => void) | undefined
onMounted(() => {
  void load()
  window.addEventListener('focus', refreshOnFocus)
  document.addEventListener('visibilitychange', refreshOnVisible)
  unsubscribe = subscribeStatisticsUpdates(() => { void load() })
})
onBeforeUnmount(() => {
  generation++
  window.removeEventListener('focus', refreshOnFocus)
  document.removeEventListener('visibilitychange', refreshOnVisible)
  unsubscribe?.()
})
</script>

<template>
  <div class="page-breadcrumb">工作空间 <ElIcon><ArrowRight /></ElIcon><span>首页</span></div>
  <div class="page-heading"><div><h1>工作概览</h1><p>查看病例与分析进度，进入病例中心或打开本地影像。</p></div><div class="heading-actions"><ElButton :icon="FolderOpened" @click="open('/patients')">病例中心</ElButton><ElButton type="primary" :icon="Monitor" @click="open('/reading?mode=local&returnTo=%2F')">本地阅片与 Mask 编辑</ElButton></div></div>
  <section class="content-panel filters"><span>检查日期</span><ElDatePicker v-model="dates" type="daterange" value-format="YYYY-MM-DD" start-placeholder="开始日期" end-placeholder="结束日期" range-separator="至" :clearable="true" @change="load" /><div class="preset-actions"><ElButton link @click="preset(7)">近 7 天</ElButton><ElButton link @click="preset(30)">近 30 天</ElButton><ElButton link @click="preset(0)">全部</ElButton></div><ElButton :icon="RefreshRight" :loading="loading" @click="load">刷新</ElButton></section>
  <ElAlert v-if="error" :title="error" type="error" :closable="false" class="statistics-error"><template #default><ElButton link type="primary" @click="load">重试</ElButton></template></ElAlert>
  <div v-loading="loading" class="statistics-body">
    <template v-if="data">
      <div class="summary-grid"><section v-for="card in cards" :key="card.label" class="content-panel metric"><span>{{ card.label }}</span><strong>{{ card.value.toLocaleString() }}</strong><small>{{ card.label === '患者数' && !data.filters.start && !data.filters.end ? '全部患者，含尚无检查的档案' : card.hint }}</small></section></div>
      <div class="detail-grid">
        <section class="content-panel statistics-panel"><div class="panel-heading"><h2>分析趋势</h2><span>检查数 / 完成分析例数</span></div><ElEmpty v-if="!trend.length" description="所选日期暂无检查" :image-size="70" /><div v-else class="trend-list"><div v-for="day in trend" :key="day.date" class="trend-row"><span>{{ day.date }}</span><div class="trend-track" :aria-label="`${day.date}：检查 ${day.examinations}，完成分析 ${day.completed}`"><div class="exam-bar" :style="{ width: `${day.examinations / trendMax * 100}%` }" /><div class="completed-bar" :style="{ width: `${day.completed / trendMax * 100}%` }" /></div><strong>{{ day.examinations }} / {{ day.completed }}</strong></div></div><div class="legend"><span><i class="exam-dot" />检查</span><span><i class="completed-dot" />完成分析</span></div></section>
        <section class="content-panel statistics-panel"><div class="panel-heading"><h2>风险分布</h2><span>当前已完成报告 {{ data.counts.confirmed_reports }} 份</span></div><div class="risk-list"><div v-for="row in riskRows" :key="row.key" class="risk-row"><span><i :style="{ background: row.color }" />{{ row.label }}</span><strong>{{ row.count }}</strong></div></div><div class="ratio"><span>高风险比例</span><strong>{{ data.high_risk_percent === null ? '—' : data.high_risk_percent.toFixed(1) + '%' }}</strong></div><p class="metric-note">按已完成报告中手动填写的风险等级统计，分母 {{ data.risk_denominator }}。<span v-if="data.counts.sample_reports">其中 {{ data.counts.sample_reports }} 份报告含样例内容。</span></p></section>
        <section class="content-panel statistics-panel detection-panel"><div><h2>检出率</h2><p class="metric-note">依据医生登记的明确结论，不由模型概率推定。</p></div><strong class="detection-value">{{ data.detection_percent === null ? '—' : data.detection_percent.toFixed(1) + '%' }}</strong><div class="detection-counts"><span>阳性 <b>{{ data.counts.detection_positive }}</b></span><span>阴性 <b>{{ data.counts.detection_negative }}</b></span><span>未填写 <b>{{ data.counts.detection_unknown }}</b></span></div><p class="metric-note">阳性 /（阳性 + 阴性），分母 {{ data.detection_denominator }}；完成报告后可在报告页登记结论。<span v-if="data.counts.detection_sample">其中 {{ data.counts.detection_sample }} 例对应含样例内容的报告。</span></p></section>
      </div>
      <p class="page-note">按检查日期筛选，同一次检查仅计当前有效分析，重复执行和人工修改不重复计数。上游修改后，过期评估、报告及结论退出当前统计。</p>
    </template>
    <ElEmpty v-else-if="!loading && !error" description="暂无统计数据" />
  </div>
</template>

<style scoped>
.filters{display:flex;align-items:center;flex-wrap:wrap;gap:12px;padding:16px 20px;margin-bottom:18px}.filters>span{font-size:13px;color:#53657a}.filters :deep(.el-date-editor){max-width:100%;width:280px;flex-grow:0}.preset-actions{display:flex;gap:12px;margin-right:auto}.statistics-body{min-height:160px}.summary-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}.metric{padding:21px;display:flex;flex-direction:column;gap:12px}.metric>span{font-size:13px;color:#64748b}.metric>strong{font-size:32px;font-weight:600;color:#253d58;font-variant-numeric:tabular-nums}.metric>small{font-size:11px;color:#8793a5;line-height:1.6}.detail-grid{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(260px,1fr);gap:18px;margin-top:18px}.statistics-panel{padding:22px;min-width:0}.panel-heading{display:flex;justify-content:space-between;flex-wrap:wrap;gap:8px}.statistics-panel h2{font-size:16px;margin:0}.panel-heading>span{font-size:11px;color:#8492a6}.trend-list{display:grid;gap:13px;max-height:300px;overflow:auto;margin-top:22px;padding-right:6px}.trend-row{display:grid;grid-template-columns:84px minmax(0,1fr) 54px;gap:12px;align-items:center;font-size:11px;color:#748398}.trend-row>strong{text-align:right;font-size:11px;font-variant-numeric:tabular-nums}.trend-track{height:20px;position:relative;background:#f5f7fa;border-radius:3px;overflow:hidden}.exam-bar,.completed-bar{height:7px;position:absolute;left:0;min-width:0;border-radius:2px}.exam-bar{background:#adc9e9;top:2px}.completed-bar{background:#3d8da9;bottom:2px}.legend{display:flex;gap:18px;font-size:11px;color:#76879b;margin-top:18px}.legend>span,.risk-row>span{display:flex;align-items:center;gap:7px}.legend i,.risk-row i{width:8px;height:8px;display:inline-block;border-radius:2px}.exam-dot{background:#adc9e9}.completed-dot{background:#3d8da9}.risk-list{margin-top:20px;display:grid;gap:16px}.risk-row{display:flex;justify-content:space-between;font-size:13px;color:#61758b}.risk-row strong{font-variant-numeric:tabular-nums}.ratio{display:flex;justify-content:space-between;align-items:center;border-top:1px solid #eaf0f5;margin-top:22px;padding-top:18px;font-size:13px;color:#61758b}.ratio strong{font-size:24px;color:#284c76}.metric-note,.page-note{font-size:11px;line-height:1.8;color:#8390a0}.detection-panel{grid-column:1/-1;display:flex;flex-wrap:wrap;align-items:center;gap:12px 28px}.detection-value{font-size:30px;color:#284c76;margin-left:auto}.detection-counts{display:flex;gap:20px;font-size:12px;color:#738499}.detection-counts b{margin-left:6px;color:#3d556e}.detection-panel>.metric-note{flex-basis:100%;margin:0}.statistics-error{margin-bottom:16px}@media(max-width:1000px){.summary-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.detail-grid{grid-template-columns:1fr}.detection-panel{grid-column:auto}}@media(max-width:550px){.metric{padding:15px}.metric>strong{font-size:27px}.statistics-panel{padding:16px}.trend-row{gap:6px;grid-template-columns:75px minmax(0,1fr) 44px}.filters{padding:14px}.detection-value{margin-left:0}.detection-counts{flex-wrap:wrap}}
</style>
