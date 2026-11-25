<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import type { GlandBounds } from '../api/psmaRegion'
import { ZoomIn, ZoomOut } from '@element-plus/icons-vue'
import { psmaSliceLabel, type psmaPlaneOrientation } from '../utils/reading/psmaPresentation'

const props = defineProps<{
  title: string
  description?: string
  slices: number[]
  slice?: number | null
  displayedSlice?: number | null
  bounds?: GlandBounds
  local?: boolean
  width?: number
  height?: number
  aspect: number
  loading?: boolean
  loadingText?: string
  error?: string
  unavailable?: string
  markers: { id: string; left: number; top: number }[]
  selectedId: string
  orientation?: ReturnType<typeof psmaPlaneOrientation>
  crosshair?: { left: number; top: number } | null
}>()
const emit = defineEmits<{ slice: [value: number]; retry: []; imagePoint: [point: [number, number]] }>()

const zoomLevels = [1, 1.5, 2, 3, 4]
const zoomIndex = ref(0)
const zoom = computed(() => zoomLevels[zoomIndex.value])
const scroller = ref<HTMLDivElement>()
const position = computed(() => Math.max(0, props.slices.indexOf(props.slice ?? -1)))
const crop = computed(() => {
  const {width, height, bounds} = props
  if (!props.local || !bounds || !width || !height) return
  const extent = ([first,last]: number[], limit: number) => {
    const padding = Math.max(2, Math.ceil((last - first + 1) * .18))
    const start = Math.max(0, first - padding)
    return {start, size: Math.min(limit, last + padding + 1) - start}
  }
  return {x: extent(bounds[0], width), y: extent(bounds[1], height)}
})
const cropAspect = computed(() => crop.value && props.width && props.height
  ? props.aspect * crop.value.x.size / props.width * props.height / crop.value.y.size : props.aspect)
const contentStyle = computed(() => {
  const box = crop.value
  if (!box) return {}
  return {left: `${-100 * box.x.start / box.x.size}%`, top: `${-100 * box.y.start / box.y.size}%`,
    width: `${100 * props.width! / box.x.size}%`, height: `${100 * props.height! / box.y.size}%`}
})
const interval = computed(() => {
  if (!props.bounds) return
  const [first, last] = props.bounds[2].map(slice => props.slices.indexOf(slice))
  if (first < 0 || last < first) return
  const range = Math.max(1, props.slices.length - 1)
  return {first, last, style: { left: `${100 * first / range}%`, width: `${100 * (last-first) / range}%` }}
})
const layer = computed(() => psmaSliceLabel(props.slices, props.displayedSlice) ?? '—')
const lastLayer = computed(() => psmaSliceLabel(props.slices, props.slices.at(-1)))
const requestedLayer = computed(() => psmaSliceLabel(props.slices, props.slice))

function selectPosition(index: number) {
  const slice = props.slices[index]
  if (slice !== undefined && slice !== props.slice) emit('slice', slice)
}

function onImageClick(event: MouseEvent) {
  const image = event.currentTarget as HTMLElement
  const { left, top, width, height } = image.getBoundingClientRect()
  if (width && height) emit('imagePoint', [(event.clientX - left) / width, (event.clientY - top) / height])
}

function onKeydown(event: KeyboardEvent) {
  if (event.target !== event.currentTarget) return
  const index = position.value
  const indices: Record<string, number> = { ArrowLeft: index - 1, ArrowUp: index - 1,
    ArrowRight: index + 1, ArrowDown: index + 1, Home: 0, End: props.slices.length - 1 }
  const next = indices[event.key]
  if (next === undefined) return
  event.preventDefault()
  selectPosition(next)
}

let lastWheel = 0
function onWheel(event: WheelEvent) {
  if (zoom.value > 1 || !event.deltaY || event.ctrlKey || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return
  const next = position.value + Math.sign(event.deltaY)
  if (next < 0 || next >= props.slices.length) return
  event.preventDefault()
  const now = performance.now()
  if (now - lastWheel < 45) return
  lastWheel = now
  selectPosition(next)
}

async function setZoom(index: number) {
  const viewport = scroller.value
  if (!viewport || index < 0 || index >= zoomLevels.length) return
  const centerX = (viewport.scrollLeft + viewport.clientWidth / 2) / viewport.scrollWidth
  const centerY = (viewport.scrollTop + viewport.clientHeight / 2) / viewport.scrollHeight
  zoomIndex.value = index
  await nextTick()
  viewport.scrollLeft = centerX * viewport.scrollWidth - viewport.clientWidth / 2
  viewport.scrollTop = centerY * viewport.scrollHeight - viewport.clientHeight / 2
}

watch(() => props.markers.find(marker => marker.id === props.selectedId), marker => {
  const viewport = scroller.value
  const image = viewport?.querySelector<HTMLElement>('.plane-content')
  if (!marker || zoom.value === 1 || !viewport || !image) return
  const imageRect = image.getBoundingClientRect(), viewportRect = viewport.getBoundingClientRect()
  viewport.scrollLeft += imageRect.left - viewportRect.left + imageRect.width * marker.left / 100 - viewport.clientWidth / 2
  viewport.scrollTop += imageRect.top - viewportRect.top + imageRect.height * marker.top / 100 - viewport.clientHeight / 2
}, { flush: 'post' })
</script>

<template>
  <section class="slice-panel">
    <header class="plane-heading">
      <div class="plane-title"><strong>{{ title }}</strong><span v-if="description">{{ description }}</span><span v-if="orientation">{{ orientation.plane }}</span></div>
      <div class="zoom-controls" role="group" :aria-label="`${title} 缩放`">
        <button type="button" :disabled="zoomIndex === 0" :aria-label="`缩小 ${title}`" :title="`缩小 ${title}`" @click="setZoom(zoomIndex - 1)"><ElIcon><ZoomOut /></ElIcon></button>
        <button type="button" :disabled="zoomIndex === 0" :aria-label="`还原 ${title} 至完整视野`" title="还原完整视野" @click="setZoom(0)">{{ zoom * 100 }}%</button>
        <button type="button" :disabled="displayedSlice == null || zoomIndex >= zoomLevels.length - 1" :aria-label="`放大 ${title}`" :title="`放大 ${title}`" @click="setZoom(zoomIndex + 1)"><ElIcon><ZoomIn /></ElIcon></button>
      </div>
    </header>
    <div
      ref="scroller"
      class="plane-viewport"
      tabindex="0"
      :aria-label="`${title} 影像，可使用方向键切换层面`"
      :aria-busy="loading"
      :style="{ '--aspect': cropAspect, '--zoom': zoom }"
      @keydown="onKeydown"
      @wheel="onWheel"
    >
      <div v-if="displayedSlice != null" class="plane-stage">
        <div class="plane-frame" role="img" :aria-label="`${title} ${layer}`">
          <div class="plane-content" :style="contentStyle" @click="onImageClick">
          <slot />

          <span v-if="crosshair" class="mapped-crosshair" :style="{ left: `${crosshair.left}%`, top: `${crosshair.top}%` }" aria-hidden="true" />
          <span
            v-for="marker in markers"
            :key="marker.id"
            class="target-marker"
            :class="{ 'label-left': marker.left > 78, selected: marker.id === selectedId }"
            :style="{ left: `${marker.left}%`, top: `${marker.top}%` }"
            :title="`靶点 ${marker.id}`"
          >{{ marker.id }}</span>
          </div>
          <template v-if="orientation">
            <span v-for="edge in (['left', 'right', 'top', 'bottom'] as const)" :key="edge" class="orientation-marker" :class="`orientation-${edge}`">{{ orientation[edge] }}</span>
          </template>
        </div>
      </div>
      <div v-else-if="error" class="plane-placeholder">
        <div class="load-state" role="alert">
          <span>{{ error }}</span>
          <ElButton link type="primary" @click="emit('retry')">重新加载</ElButton>
        </div>
      </div>
      <div v-else class="plane-placeholder" role="status">{{ loading ? loadingText || '正在加载切片…' : unavailable || '暂无影像' }}</div>
    </div>
    <div v-if="slices.length" class="slice-controls">
      <ElButton size="small" :disabled="position === 0" :aria-label="`${title} 上一层`" @click="selectPosition(position - 1)">‹</ElButton>
      <div class="range-track"><i v-if="interval" :style="interval.style" />
      <input
        type="range"
        :aria-label="`${title} 层面`"
        :aria-valuetext="requestedLayer"
        :max="Math.max(1, slices.length - 1)"
        :value="position"
        :disabled="slices.length === 1"
        @input="selectPosition(Number(($event.target as HTMLInputElement).value))"
      ></div>
      <ElButton size="small" :disabled="position >= slices.length - 1" :aria-label="`${title} 下一层`" @click="selectPosition(position + 1)">›</ElButton>
      <span class="layer-count" :data-last-layer="lastLayer">{{ layer }}</span>
    </div>
    <button v-if="interval" class="gland-range" @click="selectPosition(Math.round((interval.first+interval.last)/2))">前列腺范围 · 第 {{ interval.first+1 }}–{{ interval.last+1 }} 层</button>
  </section>
</template>

<style scoped>
.slice-panel { min-width: 0; border: 1px solid #dbe4ee; border-radius: 7px; }
.plane-heading, .plane-title, .zoom-controls, .slice-controls, .load-state { display: flex; gap: 8px; align-items: center; }
.plane-heading { min-height: 40px; justify-content: space-between; padding: 5px 10px; border-radius: 6px 6px 0 0; background: #142133; color: #eff5fc; }
.plane-title { flex-wrap: wrap; }
.plane-title span { font-size: 11px; color: #aec1d6; }
.zoom-controls { gap: 3px; }
.zoom-controls button { display: grid; min-width: 26px; min-height: 26px; place-items: center; padding: 0 4px; border: 1px solid #42536a; border-radius: 4px; background: #1c2e44; color: #eff5fc; cursor: pointer; }
.zoom-controls button:disabled { color: #8ea0b5; cursor: default; }
.plane-viewport { container-type: size; overflow: auto; height: clamp(245px, 56dvh, 680px); background: #090f18; color: #b0c1d5; }
.plane-viewport:focus-visible { outline: 2px solid #3486cf; outline-offset: -2px; }
.plane-stage { display: grid; min-width: 100%; min-height: 100%; width: max-content; place-items: center; }
.range-track{position:relative;display:flex;align-items:center;flex:1}.range-track i{position:absolute;bottom:0;height:3px;min-width:3px;background:#23ada1;pointer-events:none}.range-track input{width:100%}.gland-range{margin:0 10px 8px;background:none;border:0;color:#21746d;cursor:pointer}.plane-content{position:absolute;inset:0}.plane-frame { overflow:hidden;position: relative; width: calc(var(--zoom) * min(100cqw, 100cqh * var(--aspect))); aspect-ratio: var(--aspect); }
.plane-frame :slotted(canvas) { position: absolute; inset: 0; display: block; width: 100%; height: 100%; image-rendering: pixelated; }
.plane-placeholder { display: grid; height: 100%; place-items: center; }
.orientation-marker { position: absolute; z-index: 2; padding: 1px 4px; border-radius: 3px; background: #090f18c9; color: #fff; font-size: 11px; font-weight: 700; pointer-events: none; }
.orientation-left { left: 5px; top: 50%; transform: translateY(-50%); }
.orientation-right { right: 5px; top: 50%; transform: translateY(-50%); }
.orientation-top { top: 5px; left: 50%; transform: translateX(-50%); }
.orientation-bottom { bottom: 5px; left: 50%; transform: translateX(-50%); }
.mapped-crosshair { position: absolute; z-index: 2; width: 24px; height: 24px; color: #76eefb; transform: translate(-50%, -50%); pointer-events: none; filter: drop-shadow(0 0 1px #000); }
.mapped-crosshair::before, .mapped-crosshair::after { position: absolute; background: currentColor; content: ''; }
.mapped-crosshair::before { inset: 11px 0 auto; height: 2px; }
.mapped-crosshair::after { inset: 0 auto 0 11px; width: 2px; }
.target-marker { position: absolute; z-index: 1; height: 16px; padding-left: 17px; transform: translate(-8px, -8px); color: #fff4a3; font-size: 11px; font-weight: 700; line-height: 16px; white-space: nowrap; text-shadow: 0 0 2px #000, 0 1px 2px #000; }
.target-marker::before { position: absolute; box-sizing: border-box; left: 1px; top: 1px; width: 14px; height: 14px; border: 1px solid currentColor; border-radius: 50%; box-shadow: 0 0 0 1px #111; content: ''; }
.target-marker.selected { z-index: 2; color: #fff; }
.target-marker.selected::before { border-width: 2px; }
.target-marker.label-left { padding: 0 17px 0 0; transform: translate(calc(-100% + 8px), -8px); text-align: right; }
.target-marker.label-left::before { left: auto; right: 1px; }
.slice-controls, .load-state { padding: 7px 10px; font-variant-numeric: tabular-nums; }
.slice-controls input { flex: 1; min-width: 40px; accent-color: #245d94; }
.layer-count { flex: none; color: #3e536c; text-align: right; white-space: nowrap; }
.layer-count::before { display: block; height: 0; visibility: hidden; content: attr(data-last-layer); }
.slice-controls .el-button { min-width: 26px; margin: 0; padding: 3px 7px; font-size: 16px; }
.load-state { flex-wrap: wrap; justify-content: center; color: #b0c1d5; }
@media (max-width: 700px) { .plane-viewport { height: clamp(210px, 47dvh, 420px); } }
</style>
