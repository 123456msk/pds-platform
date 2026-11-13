<script setup lang="ts">
import { computed } from 'vue'
import type { ReadingSource } from '../../api/reading'
import type { ReadingProbe } from '../../utils/reading/types'
import { originalDicomSlice, probeHeadToFootSlice } from '../../utils/reading/probeMetadata'
import { headToFootAxis } from '../../utils/reading/headToFoot'

const props = defineProps<{ probe: ReadingProbe | null; source: ReadingSource | null }>()
const number = (value: number, digits = 2) => Number.isFinite(value) ? Number(value.toFixed(digits)).toString() : '—'
const coordinates = computed(() => {
  if (!props.probe) return '—'
  return props.probe.worldLps.map((value, axis) => {
    const directions = [['R', 'L'], ['A', 'P'], ['I', 'S']]
    if (axis === 2) return `Z ${number(value)}`
    return `${directions[axis]![value < 0 ? 0 : 1]} ${number(Math.abs(value))}`
  }).join(' · ')
})
const originalSlice = computed(() => originalDicomSlice(props.source, props.probe))
const headToFootSlice = computed(() => probeHeadToFootSlice(props.source, props.probe))
const axialProbe = computed(() => props.probe?.axis === (headToFootAxis(props.source?.image.geometry)?.axis ?? props.probe?.headToFootAxis))
</script>

<template>
  <section class="data-probe" aria-label="影像数据信息">
    <div class="probe-heading"><h2>数据信息</h2><span>{{ probe?.planeTitle || '' }}</span></div>
    <template v-if="probe && source">
      <div class="probe-source" :title="source.label">{{ source.label }}</div>
      <dl>
        <div><dt>位置 <small>mm</small></dt><dd>{{ coordinates }}</dd></div>
        <div><dt>体素 IJK <small>从 0 起</small></dt><dd>{{ probe.inside ? probe.ijk.join(', ') : '—' }}</dd></div>
        <div><dt title="按切片中心的患者 Z 坐标，从头到脚编号；与对齐范围一致">从头到脚层序</dt><dd>{{ headToFootSlice ? `${headToFootSlice.index} / ${headToFootSlice.count}` : '—' }}<small v-if="headToFootSlice"> · {{ axialProbe ? '当前层' : '定位层' }}</small></dd></div>
        <div><dt title="DICOM Instance Number (0020,0013)">原始层号</dt><dd>{{ originalSlice ? originalSlice.instance : '未提供' }}<small v-if="originalSlice?.frame"> · 帧 {{ originalSlice.frame }}</small></dd></div>
        <div><dt>像素值</dt><dd>{{ probe.inside && probe.value !== null ? number(probe.value, 4) : '—' }}</dd></div>
        <div><dt>层间距</dt><dd>{{ number(probe.spacing, 3) }} <small>mm</small></dd></div>
        <div><dt>窗宽 / 窗位</dt><dd>{{ number(probe.windowWidth) }} / {{ number(probe.windowCenter) }}</dd></div>
      </dl>
    </template>
    <div v-else class="probe-empty">—</div>
  </section>
</template>

<style scoped>
.data-probe{padding:14px 15px;border-bottom:1px solid #263347;background:#0d1826;font-size:10px;font-variant-numeric:tabular-nums}.probe-heading{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:9px}.probe-heading h2{margin:0;font-size:12px;font-weight:500;color:#c0d4eb}.probe-heading>span{font-size:10px;color:#75c6e8}.probe-source{color:#8faecb;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-bottom:10px;font-size:10px}.data-probe dl{display:grid;gap:7px;margin:0}.data-probe dl>div{display:grid;grid-template-columns:76px minmax(0,1fr);align-items:baseline;gap:5px}.data-probe dt{color:#7895b2;white-space:nowrap}.data-probe dd{margin:0;color:#ccdeee;overflow-wrap:anywhere;text-align:right;line-height:1.5}.data-probe small{font-size:9px;color:#738da6}.probe-empty{color:#526c87;height:21px}
</style>
