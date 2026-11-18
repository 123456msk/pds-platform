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
    <details>
      <summary><span>影像信息</span><small>{{ probe?.planeTitle || '' }}</small><span class="expand-label">详情</span></summary>
      <div v-if="source" class="detail-fields">
        <div class="probe-source" :title="source.image.name">{{ source.image.name }}</div>
        <dl>
          <div><dt>尺寸</dt><dd>{{ source.image.shape.slice(0, 3).join(' × ') }}</dd></div>
          <div><dt>间距 mm</dt><dd>{{ source.image.spacing.map(value => number(value, 3)).join(' × ') }}</dd></div>
          <template v-if="probe">
            <div><dt>位置 mm</dt><dd>{{ coordinates }}</dd></div>
            <div><dt>体素 IJK</dt><dd>{{ probe.inside ? probe.ijk.join(', ') : '—' }}</dd></div>
            <div><dt>原始层号</dt><dd>{{ originalSlice ? originalSlice.instance : '未提供' }}</dd></div>
            <div><dt>层间距 mm</dt><dd>{{ number(probe.spacing, 3) }}</dd></div>
            <div><dt>窗宽 / 窗位</dt><dd>{{ number(probe.windowWidth) }} / {{ number(probe.windowCenter) }}</dd></div>
          </template>
        </dl>
      </div>
    </details>
    <div v-if="source" class="probe-summary">
      <span :title="axialProbe ? '当前从头到脚层序' : '定位层序'">层序 {{ headToFootSlice ? `${headToFootSlice.index} / ${headToFootSlice.count}` : '—' }}</span>
      <span>像素 {{ probe?.inside && probe.value !== null ? number(probe.value, 4) : '—' }}</span>
    </div>
  </section>
</template>

<style scoped>
.data-probe{padding:10px 15px;border-bottom:1px solid #263347;background:#0d1826;font-size:10px;font-variant-numeric:tabular-nums}.data-probe summary{display:flex;align-items:center;gap:8px;cursor:pointer;color:#bdd2e9;list-style:none;font-size:11px}.data-probe summary::-webkit-details-marker{display:none}.data-probe summary small{margin-left:auto;color:#75c6e8;font-size:10px}.expand-label{color:#688eae;font-size:10px}.expand-label::after{content:' ▾'}details[open] .expand-label::after{content:' ▴'}.probe-summary{display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;margin-top:9px;color:#8ba8c5}.detail-fields{padding-top:12px;max-height:220px;overflow:auto}.probe-source{color:#8faecb;overflow-wrap:anywhere;margin-bottom:10px;font-size:10px}.data-probe dl{display:grid;gap:7px;margin:0}.data-probe dl>div{display:grid;grid-template-columns:62px minmax(0,1fr);align-items:baseline;gap:5px}.data-probe dt{color:#7895b2;white-space:nowrap}.data-probe dd{margin:0;color:#ccdeee;overflow-wrap:anywhere;text-align:right;line-height:1.5}
</style>
