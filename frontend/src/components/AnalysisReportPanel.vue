<script setup lang="ts">
import { computed } from 'vue'
import { ArrowRight, Document } from '@element-plus/icons-vue'
import type { Workflow } from '../api/workflow'

const props = defineProps<{ workflow: Workflow; hotspotsReady: boolean }>()
defineEmits<{ open: [] }>()
const report = computed(() => props.workflow.report)
const confirmed = computed(() => report.value?.status === 'confirmed')
const prediction = computed(() => props.workflow.stages.prediction)
const riskReady = computed(() => prediction.value?.status === 'succeeded')
const positioningReady = computed(() => ['segmentation', 'alignment'].every(phase => props.workflow.stages[phase]?.status === 'succeeded'))
const heading = computed(() => {
  if (report.value?.evidence_stale) return '报告引用的结果已更新'
  if (confirmed.value) return '报告已完成'
  if (report.value) return '报告草稿已生成'
  return riskReady.value ? '正在准备报告草稿' : '等待风险评估'
})
const description = computed(() => {
  if (report.value?.evidence_stale) return '打开报告，核对最新分析结果。'
  if (confirmed.value) return '可查看医生确认的诊断报告。'
  if (report.value) return '可进入报告页面核对分析结果，填写诊断意见。'
  return '风险评估完成后即可打开报告草稿。'
})
</script>

<template>
  <aside class="report-preview content-panel" aria-labelledby="preview-title">
    <h2 id="preview-title"><ElIcon><Document /></ElIcon>{{ confirmed ? '诊断报告' : '报告草稿' }}</h2>
    <div class="document-preview" aria-hidden="true">
      <div class="paper"><i/><i/><i/><i/></div>
    </div>
    <h3>{{ heading }}</h3>
    <p>{{ description }}</p>
    <dl>
      <div><dt>分割与对齐</dt><dd :class="{ ready: positioningReady }">{{ positioningReady ? '已就绪' : '待完成' }}</dd></div>
      <div><dt>风险评估</dt><dd :class="{ ready: riskReady }">{{ riskReady ? '已生成' : prediction?.status === 'running' ? '执行中' : '待生成' }}</dd></div>
      <div><dt>本次对齐的热图与靶点</dt><dd :class="{ ready: hotspotsReady }">{{ hotspotsReady ? '已就绪' : '待生成' }}</dd></div>
    </dl>
    <ElButton class="open-report" type="primary" plain :disabled="!report" @click="$emit('open')">
      {{ confirmed ? '查看诊断报告' : '打开报告草稿' }}<ElIcon><ArrowRight /></ElIcon>
    </ElButton>
  </aside>
</template>

<style scoped>
.report-preview { min-width: 0; padding: clamp(18px, 1.4vw, 26px); border: 1px solid #cedee9; border-radius: 10px; color: #183952; }
h2 { display: flex; align-items: center; gap: 8px; margin: 0; font-size: 19px; }
h2 .el-icon { color: #286eaf; }
.document-preview { display: grid; place-items: center; height: 96px; margin: 16px 0; border-radius: 6px; border: 1px solid #d9e5ed; background: #f0f5f8; }
.paper { display: grid; align-content: center; gap: 5px; width: 85px; height: 65px; padding: 0 12px; box-sizing: border-box; background: #fff; border: 1px solid #c5d8e6; box-shadow: 3px 4px 0 #dbe8f0; transform: rotate(-4deg); }
.paper i { height: 2px; background: #d5e1e9; }
.paper i:first-child { width: 40%; height: 3px; background: #6792ae; }
.paper i:last-child { width: 66%; }
h3 { margin: 0; font-size: 16px; }
p { margin: 6px 0 16px; color: #546e82; line-height: 1.6; font-size: 13px; }
dl { margin: 0 0 20px; font-size: 13px; }
dl div { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; padding: 10px 0; border-block-start: 1px solid #e0e8ee; }
dl div:last-child { border-block-end: 1px solid #e0e8ee; }
dd { margin: 0; color: #687c8d; white-space: nowrap; }
dd.ready { color: #177866; }
.open-report { width: 100%; }
.open-report .el-icon { margin-left: 5px; }
</style>
