<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { RouteLocationRaw } from 'vue-router'
import type { HeatmapTarget } from '../api/hotspots'
import { toNativePetIndex, type PsmaPetFrame, type PsmaRegionFrame, type PsmaRegionMetadata } from '../api/psmaRegion'
import { psmaLpsPosition, psmaPlaneOrientation, psmaSliceLabel, resolvePsmaFrames } from '../utils/reading/psmaPresentation'
import { PET_HEAT_COLORS } from '../utils/reading/colorMaps'
import PsmaSlicePanel from './PsmaSlicePanel.vue'

const props = defineProps<{
  metadata?: PsmaRegionMetadata | null
  frame?: PsmaRegionFrame | null
  slice?: number | null
  petFrame?: PsmaPetFrame | null
  petSlice?: number | null
  petLoading?: boolean
  preparingVolumes?: boolean
  volumesReady?: boolean
  petError?: string
  targets: HeatmapTarget[]
  rangeLoading?: boolean
  rangeError?: string
  initialTarget?: string
  loading?: boolean
  error?: string
  targetLoading?: boolean
  targetError?: string
  canRetryTargets?: boolean
  originalReading?: RouteLocationRaw
  notice?: string
}>()
const emit = defineEmits<{
  slice: [value: number]
  petSlice: [value: number]
  retry: []
  retryPet: []
  fullRange: []
  back: []
  retryTargets: []
}>()

const mriCanvas = ref<HTMLCanvasElement>()
const petCanvas = ref<HTMLCanvasElement>()
const heatmapCanvas = ref<HTMLCanvasElement>()
const contourCanvas = ref<HTMLCanvasElement>()
const petContour = ref<HTMLCanvasElement>()
const localView = ref(false), originalPet = ref(false)
const selectedId = ref('')
const mriPoint = ref<[number, number]>()
const showHeatmap = ref(true)
const showContour = ref(true)
const showTargets = ref(true)
const followMri = ref(true)
const opacity = ref(50)
const rangeMode = ref<'enhanced' | 'full'>('enhanced')
const palette = [[32, 16, 60], [94, 46, 120], [165, 73, 122], [236, 130, 72], [255, 233, 148]]
const uptakeRamp = `linear-gradient(90deg, ${palette.map(color => `rgb(${color.join(', ')})`).join(', ')})`
const originalRamp = `linear-gradient(90deg, ${Array.from({length:256}, (_, i) =>
  `rgb(${PET_HEAT_COLORS[i*3]}, ${PET_HEAT_COLORS[i*3+1]}, ${PET_HEAT_COLORS[i*3+2]})`).join(', ')})`
const ramp = computed(() => originalPet.value ? originalRamp : uptakeRamp)

const nativePet = computed(() => props.metadata?.pet_full_fov ? props.metadata.native_pet : undefined)
const mappedPetOnly = computed(() => !!props.metadata?.legacy_region && !nativePet.value)
const hasPetTransform = computed(() => !!nativePet.value?.mri_to_pet_index)
const hasMriOverlay = computed(() => !!props.metadata?.mri_overlay_available)
const mriSlices = computed(() => props.metadata?.slices ?? [])
const petSlices = computed(() => nativePet.value?.slices ?? (mappedPetOnly.value ? mriSlices.value : []))
const fullRange = computed(() => nativePet.value ? nativePet.value.range : props.metadata?.pet_full_range)
const enhancedRange = computed(() => hasMriOverlay.value && !props.metadata?.empty_signal ? props.metadata?.pet_range : undefined)
const activeRange = computed(() => {
  const fallback = props.petFrame?.window ?? props.metadata?.pet_full_range
  return rangeMode.value === 'full' ? fullRange.value ?? enhancedRange.value ?? fallback
    : enhancedRange.value ?? fullRange.value ?? fallback
})
const needsFullRange = computed(() => !!nativePet.value && !fullRange.value)
function selectRange(mode: 'enhanced' | 'full') {
  rangeMode.value = mode
  if (mode === 'full' && needsFullRange.value) emit('fullRange')
}
const mriAspect = computed(() => frameAspect(props.metadata))
const petAspect = computed(() => frameAspect(nativePet.value ?? (mappedPetOnly.value ? props.metadata : undefined)))
const mriOrientation = computed(() => psmaPlaneOrientation(props.metadata?.mri_affine_lps))
const petOrientation = computed(() => mappedPetOnly.value ? mriOrientation.value : psmaPlaneOrientation(nativePet.value?.affine_lps))
const lowerClipped = computed(() => !originalPet.value && rangeMode.value === 'enhanced' && activeRange.value && (!fullRange.value || activeRange.value[0] > fullRange.value[0]))
const upperClipped = computed(() => !originalPet.value && rangeMode.value === 'enhanced' && activeRange.value && (!fullRange.value || activeRange.value[1] < fullRange.value[1]))
const visibleTargets = computed(() => props.targets.filter(target => target.included !== false))
const selectedTarget = computed(() => visibleTargets.value.find(target => target.id === selectedId.value))
const currentMriPoint = computed(() => props.slice != null ? mriIndexAt(props.slice, selectedTarget.value) : undefined)
const mappedPetPoint = computed(() => currentMriPoint.value && nativePet.value
  ? toNativePetIndex(nativePet.value, currentMriPoint.value) : undefined)
const outsideLinkedRange = computed(() => hasPetTransform.value && followMri.value && props.slice != null
  && linkedPetSlice(props.slice, selectedTarget.value) === undefined)
const currentFrames = computed(() => resolvePsmaFrames(
  { frame: props.frame, slice: props.slice, failed: !!props.error },
  { frame: props.petFrame, slice: props.petSlice, failed: !!props.petError },
))
const displayed = computed<typeof currentFrames.value>(previous => {
  const current = currentFrames.value
  if (!props.volumesReady || !props.metadata || !previous) return current
  // Keep the last canvas in place while the next local plane is read.
  return {
    mri: current.mri ?? (props.loading && !props.error ? previous.mri : undefined),
    pet: current.pet ?? (props.petLoading && !props.petError ? previous.pet : undefined),
  }
})
const loadingText = computed(() => props.preparingVolumes ? '正在准备整套影像…' : '正在加载切片…')
const displayedPet = computed(() => mappedPetOnly.value ? displayed.value.mri : displayed.value.pet)
// Both images use one transfer function. The MRI keeps the mapped PET values.
const displayRange = computed(() => originalPet.value
  ? props.petFrame?.window ?? nativePet.value?.range ?? activeRange.value
  : activeRange.value)
const mriCrosshair = computed(() => {
  const meta = props.metadata, point = currentMriPoint.value
  return hasPetTransform.value && meta && point && displayed.value.mri && displayed.value.mri.slice === props.slice
    ? pointMarker(point[0], point[1], meta) : undefined
})
const petCrosshair = computed(() => {
  const meta = nativePet.value, point = mappedPetPoint.value
  return meta && point && displayed.value.pet?.slice === Math.round(point[2])
    ? pointMarker(point[0], point[1], meta) : undefined
})
const petMappedLabel = computed(() => {
  const meta = nativePet.value, point = mappedPetPoint.value
  if (!meta || !point || !pointMarker(point[0], point[1], meta)) return undefined
  const layer = psmaSliceLabel(meta.slices, Math.round(point[2]))
  const lps = psmaLpsPosition(meta.affine_lps, point)
  return layer ? `${layer}${lps ? ` · LPS (${formatCoordinates(lps)}) mm` : ''}` : undefined
})
const showOriginalReading = computed(() => !!props.originalReading &&
  (!!props.error || !!props.petError || (props.metadata && (!props.metadata.mri_full_fov || !nativePet.value))))
const mriMarkers = computed(() => {
  const meta = props.metadata
  if (!showTargets.value || !meta || !hasMriOverlay.value) return []
  return visibleTargets.value.flatMap(target => {
    const point = mriTargetIndex(target)
    if (!point || mriTargetSlice(target) !== displayed.value.mri?.slice) return []
    const marker = targetMarker(target.id, point[0], point[1], meta)
    return marker ? [marker] : []
  })
})
const petMarkers = computed(() => {
  if (mappedPetOnly.value) return mriMarkers.value
  const meta = nativePet.value
  if (!meta || !showTargets.value || !displayed.value.pet) return []
  return visibleTargets.value.flatMap(target => {
    const mriPoint = mriTargetIndex(target)
    const point = mriPoint ? toNativePetIndex(meta, mriPoint) : undefined
    if (!point || Math.round(point[2]) !== displayed.value.pet?.slice) return []
    const marker = targetMarker(target.id, point[0], point[1], meta)
    return marker ? [marker] : []
  })
})

const valueFormat = new Intl.NumberFormat('zh-CN', { maximumSignificantDigits: 4 })
const coordinateFormat = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1, useGrouping: false })
const formatValue = (value: number) => value && Math.abs(value) < .01 ? value.toExponential(2) : valueFormat.format(value)
const formatCoordinates = (values?: number[]) => values?.length === 3 && values.every(Number.isFinite)
  ? values.map(value => coordinateFormat.format(value)).join(', ')
  : '—'

function frameAspect(meta: { width: number; height: number; spacing: [number, number] } | null | undefined) {
  return meta ? meta.width * meta.spacing[0] / (meta.height * meta.spacing[1]) : 1
}

function pointMarker(x: number, y: number, { width, height }: { width: number; height: number }) {
  if (!Number.isFinite(x) || !Number.isFinite(y) || x < -.5 || y < -.5 || x >= width - .5 || y >= height - .5) return undefined
  return { left: 100 * (x + .5) / width, top: 100 * (y + .5) / height }
}

function targetMarker(id: string, x: number, y: number, dimensions: { width: number; height: number }) {
  const point = pointMarker(x, y, dimensions)
  return point ? { id, ...point } : undefined
}

function mriTargetIndex(target: HeatmapTarget) {
  const offset = props.metadata?.mri_overlay_offset
  if (!hasMriOverlay.value || !offset || target.mri_index?.length !== 3) return undefined
  return target.mri_index.map((index, axis) => index + offset[axis])
}

function mriTargetSlice(target: HeatmapTarget) {
  const offset = props.metadata?.mri_overlay_offset
  return hasMriOverlay.value && offset ? target.slice + offset[2] : undefined
}

function mriIndexAt(slice: number, target?: HeatmapTarget) {
  const meta = props.metadata
  if (!meta) return undefined
  const position = target && mriTargetIndex(target)
  return position ?? [...(mriPoint.value ?? [(meta.width - 1) / 2, (meta.height - 1) / 2]), slice]
}

function linkedPetSlice(slice: number, target?: HeatmapTarget) {
  const meta = props.metadata
  const index = mriIndexAt(slice, target)
  if (!meta?.native_pet || !hasPetTransform.value || !index) return
  const point = toNativePetIndex(meta.native_pet, index)
  const linked = point ? Math.round(point[2]) : undefined
  return linked !== undefined && meta.native_pet.slices.includes(linked) ? linked : undefined
}

function syncPet(slice: number, target?: HeatmapTarget) {
  const linked = linkedPetSlice(slice, target)
  if (linked !== undefined) emit('petSlice', linked)
}

function selectMriSlice(slice: number) {
  const target = visibleTargets.value.find(target => target.id === selectedId.value)
  if (target && mriTargetSlice(target) !== slice) selectedId.value = ''
  emit('slice', slice)
  if (followMri.value) syncPet(slice)
}

function selectPetSlice(slice: number) {
  if (mappedPetOnly.value) { selectMriSlice(slice); return }
  followMri.value = false
  emit('petSlice', slice)
}

function selectMriPoint(point: [number, number]) {
  const meta = props.metadata
  if (!meta || props.slice == null || !hasPetTransform.value) return
  selectedId.value = ''
  mriPoint.value = [Math.max(0, Math.min(meta.width - 1, point[0] * meta.width - .5)),
    Math.max(0, Math.min(meta.height - 1, point[1] * meta.height - .5))]
  if (followMri.value) syncPet(props.slice)
}

function selectTarget(target: HeatmapTarget) {
  const slice = mriTargetSlice(target)
  if (slice === undefined || !mriSlices.value.includes(slice)) return
  selectedId.value = target.id
  showTargets.value = true
  emit('slice', slice)
  syncPet(slice, target)
}

let targetOpened = false
watch([() => props.metadata, visibleTargets, () => props.initialTarget], () => {
  const target = visibleTargets.value.find(item => item.id === props.initialTarget)
  if (!targetOpened && props.metadata && target) { targetOpened = true; selectTarget(target) }
}, {flush:'post', immediate:true})

watch(localView, enabled => {
  if (!enabled) return
  const mriRange = props.metadata?.mri_bounds?.[2]
  if (mriRange && (props.slice == null || props.slice < mriRange[0] || props.slice > mriRange[1])) {
    selectMriSlice(Math.floor((mriRange[0] + mriRange[1]) / 2))
  }
  const petRange = nativePet.value?.bounds?.[2]
  if (petRange && (!followMri.value || !hasPetTransform.value) &&
      (props.petSlice == null || props.petSlice < petRange[0] || props.petSlice > petRange[1])) {
    emit('petSlice', Math.floor((petRange[0] + petRange[1]) / 2))
  }
})

function setFollowMri(value: boolean) {
  followMri.value = value
  if (value && props.slice != null) syncPet(props.slice, visibleTargets.value.find(target => target.id === selectedId.value))
}

watch(visibleTargets, targets => {
  if (selectedId.value && !targets.some(target => target.id === selectedId.value)) selectedId.value = ''
})
function canvasPixels(canvas: HTMLCanvasElement, width: number, height: number, transparent = false) {
  if (canvas.width !== width) canvas.width = width
  if (canvas.height !== height) canvas.height = height
  const context = canvas.getContext('2d', { alpha: transparent })
  return context ? { context, image: context.createImageData(width, height) } : null
}

function colorTable() {
  const table = new Uint8ClampedArray(256 * 3)
  const steps = palette.length - 1
  for (let index = 0; index < 256; index++) {
    const position = index / 255 * steps
    const segment = Math.min(Math.floor(position), steps - 1)
    const mix = position - segment
    for (let channel = 0; channel < 3; channel++) {
      const start = palette[segment][channel]
      table[index * 3 + channel] = start + mix * (palette[segment + 1][channel] - start)
    }
  }
  return table
}
const colors = colorTable()
const byte = (value: number) => Math.max(0, Math.min(255, value)) | 0

function paintMri(canvas: HTMLCanvasElement, frame: PsmaRegionFrame, meta: PsmaRegionMetadata) {
  const { width, height, mri_window: [low, high] } = meta
  const buffer = canvasPixels(canvas, width, height)
  if (!buffer) return
  const { context, image } = buffer
  const scale = 255 / Math.max(high - low, 1e-8)
  for (let index = 0; index < frame.mri.length; index++) {
    const value = frame.mri[index]
    const gray = Number.isFinite(value) ? byte((value - low) * scale) : 0
    const offset = index * 4
    image.data[offset] = image.data[offset + 1] = image.data[offset + 2] = gray
    image.data[offset + 3] = 255
  }
  context.putImageData(image, 0, 0)
}

function paintUptake(canvas: HTMLCanvasElement, { width, height }: { width: number; height: number },
  values: Float64Array, [low, high]: [number, number], support?: Uint8Array, gland?: Uint8Array, table: ArrayLike<number> = colors) {
  const buffer = canvasPixels(canvas, width, height, !!gland)
  if (!buffer) return
  const { context, image } = buffer
  const scale = 255 / Math.max(high - low, 1e-8)
  for (let index = 0; index < values.length; index++) {
    const rgba = index * 4
    const value = values[index]
    if ((!support || support[index]) && (!gland || gland[index]) && Number.isFinite(value)) {
      const rgb = byte(Math.round((value - low) * scale)) * 3
      image.data[rgba] = table[rgb]
      image.data[rgba + 1] = table[rgb + 1]
      image.data[rgba + 2] = table[rgb + 2]
      image.data[rgba + 3] = 255
    } else if (!gland) {
      image.data[rgba] = 9
      image.data[rgba + 1] = 15
      image.data[rgba + 2] = 24
      image.data[rgba + 3] = 255
    }
  }
  context.putImageData(image, 0, 0)
}

function paintContour(canvas: HTMLCanvasElement, frame: {mask: Uint8Array}, { width, height }: {width:number;height:number}) {
  const buffer = canvasPixels(canvas, width, height, true)
  if (!buffer) return
  const { context, image } = buffer
  const { mask } = frame
  for (let index = 0; index < mask.length; index++) {
    if (!mask[index]) continue
    const x = index % width
    const y = Math.floor(index / width)
    if (x > 0 && x < width - 1 && y > 0 && y < height - 1 && mask[index - 1] && mask[index + 1]
      && mask[index - width] && mask[index + width]) continue
    const offset = index * 4
    image.data[offset] = 117
    image.data[offset + 1] = 237
    image.data[offset + 2] = 251
    image.data[offset + 3] = 255
  }
  context.putImageData(image, 0, 0)
}

watch([mriCanvas, () => displayed.value.mri, () => props.metadata], ([canvas, frame, meta]) => {
  if (canvas && frame && meta) paintMri(canvas, frame, meta)
}, { flush: 'post' })
watch([heatmapCanvas, () => displayed.value.mri, () => props.metadata, displayRange, originalPet], ([canvas, frame, meta, range, original]) => {
  if (canvas && frame && meta?.mri_overlay_available && range && !meta.empty_signal) paintUptake(canvas, meta, frame.pet, range, frame.support, frame.mask, original ? PET_HEAT_COLORS : colors)
}, { flush: 'post' })
watch([contourCanvas, () => displayed.value.mri, () => props.metadata], ([canvas, frame, meta]) => {
  if (canvas && frame && meta?.mri_overlay_available) paintContour(canvas, frame, meta)
}, { flush: 'post' })
watch([petContour, displayedPet, nativePet], ([canvas, frame, native]) => {
  if (!canvas || !native || !frame || !('pixels' in frame)) return
  if (frame.mask) paintContour(canvas, {mask:frame.mask}, native)
  else canvas.getContext('2d')?.clearRect(0, 0, canvas.width, canvas.height)
}, {flush:'post'})
watch([petCanvas, displayedPet, nativePet, () => props.metadata, displayRange, originalPet], ([canvas, pet, native, meta, range, original]) => {
  if (!canvas || !pet || !range) return
  if (native && 'pixels' in pet) paintUptake(canvas, native, pet.pixels, range, undefined, undefined, original ? PET_HEAT_COLORS : colors)
  else if (meta && 'support' in pet) paintUptake(canvas, meta, pet.pet, range, pet.support)
}, { flush: 'post' })
</script>

<template>
  <section class="region-viewer" aria-label="PSMA 摄取与靶点阅片">
    <header class="region-toolbar">
      <div class="toolbar-title">
        <ElButton size="small" @click="emit('back')">返回</ElButton>
        <h3>PSMA 摄取与靶点</h3>
      </div>
      <div class="layer-tools" aria-label="阅片叠加设置">
        <ElRadioGroup v-model="localView" size="small" aria-label="视野"><ElRadioButton :value="false">完整视野</ElRadioButton><ElRadioButton :value="true" :disabled="!metadata?.mri_bounds && !nativePet?.bounds">前列腺局部</ElRadioButton></ElRadioGroup>
        <ElRadioGroup v-model="originalPet" size="small" aria-label="PET 显示"><ElRadioButton :value="false">摄取伪彩</ElRadioButton><ElRadioButton :value="true" :disabled="!nativePet">原始 PET</ElRadioButton></ElRadioGroup>
        <ElCheckbox v-model="showTargets">靶点标记</ElCheckbox>
        <ElPopover placement="bottom-end" trigger="click" :width="220">
          <template #reference><ElButton size="small">叠加设置</ElButton></template>
          <div class="overlay-settings">
            <ElCheckbox v-model="showHeatmap" :disabled="!hasMriOverlay">摄取热力图</ElCheckbox>
            <label class="opacity-control">
              <span>不透明度 {{ opacity }}%</span>
              <input v-model.number="opacity" type="range" min="0" max="100" :disabled="!hasMriOverlay || !showHeatmap" aria-label="热力图不透明度">
            </label>
            <ElCheckbox v-model="showContour" :disabled="!hasMriOverlay && !nativePet?.bounds">前列腺轮廓</ElCheckbox>
            <ElCheckbox v-if="hasPetTransform" :model-value="followMri" @update:model-value="setFollowMri(Boolean($event))">PET 随 MRI 切层</ElCheckbox>
          </div>
        </ElPopover>
      </div>
    </header>

    <div class="region-planes">
      <PsmaSlicePanel title="MRI · T2WI" :description="metadata ? (localView && metadata.mri_bounds ? '前列腺局部' : metadata.mri_full_fov ? '完整原始序列' : '已保存的 MRI 区域') : ''" :slices="mriSlices" :slice="slice"
        :displayed-slice="displayed.mri?.slice" :bounds="metadata?.mri_bounds" :local="localView" :width="metadata?.width" :height="metadata?.height" :aspect="mriAspect" :loading="loading" :loading-text="loadingText" :error="error"
        :markers="mriMarkers" :selected-id="selectedId" :orientation="mriOrientation" :crosshair="mriCrosshair"
        @slice="selectMriSlice" @retry="emit('retry')" @image-point="selectMriPoint">
        <canvas ref="mriCanvas" aria-hidden="true" />
        <canvas v-show="hasMriOverlay && showHeatmap" ref="heatmapCanvas" :style="{ opacity: opacity / 100 }" aria-hidden="true" />
        <canvas v-show="hasMriOverlay && showContour" ref="contourCanvas" aria-hidden="true" />
      </PsmaSlicePanel>
      <PsmaSlicePanel title="PSMA PET" :description="nativePet ? (localView && nativePet.bounds ? '前列腺局部' : '完整原始序列') : mappedPetOnly ? 'MRI 空间的区域映射' : ''"
        :slices="petSlices" :slice="mappedPetOnly ? slice : petSlice" :displayed-slice="displayedPet?.slice"
        :bounds="nativePet?.bounds" :local="localView" :width="nativePet?.width" :height="nativePet?.height" :aspect="petAspect" :loading="nativePet ? petLoading : (mappedPetOnly || !metadata) && loading" :loading-text="loadingText" :error="mappedPetOnly ? error : petError"
        :unavailable="metadata && !nativePet && !mappedPetOnly ? '原始 PET 序列当前不可读取' : undefined"
        :markers="petMarkers" :selected-id="selectedId" :orientation="petOrientation" :crosshair="petCrosshair"
        @slice="selectPetSlice" @retry="mappedPetOnly ? emit('retry') : emit('retryPet')">
        <canvas ref="petCanvas" aria-hidden="true" />
        <canvas v-show="showContour && nativePet?.bounds" ref="petContour" aria-hidden="true" />
      </PsmaSlicePanel>
    </div>

    <div v-if="displayRange && (displayed.mri || displayedPet) && (nativePet || enhancedRange || mappedPetOnly)" class="legend">
      <div class="legend-label">
        <div class="legend-title"><strong>PET 摄取强度</strong><small>{{ metadata?.intensity_label || '源 PET 摄取值' }}</small></div>
        <div v-if="(enhancedRange || nativePet) && !originalPet" class="range-modes" role="group" aria-label="PET 色阶范围">
          <button type="button" :aria-pressed="rangeMode === 'enhanced'" @click="selectRange('enhanced')">{{ enhancedRange ? '增强对比' : '切片窗宽' }}</button>
          <button type="button" :aria-pressed="rangeMode === 'full' && !needsFullRange" :disabled="rangeLoading" @click="selectRange('full')">{{ nativePet?.inferred_range || !nativePet ? '区域范围' : '完整范围' }}</button>
        </div>
      </div>
      <p v-if="rangeMode === 'full' && !originalPet && rangeLoading" class="reader-notice" role="status">正在读取完整摄取范围…</p>
      <p v-else-if="rangeMode === 'full' && !originalPet && rangeError" class="reader-notice" role="alert">{{ rangeError }}</p>
      <div class="color-scale" :style="{ background: ramp }" />
      <div class="legend-ticks">
        <span>{{ lowerClipped ? '≤ ' : '' }}{{ formatValue(displayRange[0]) }}</span>
        <span>{{ formatValue(displayRange[0] / 2 + displayRange[1] / 2) }}</span>
        <span>{{ upperClipped ? '≥ ' : '' }}{{ formatValue(displayRange[1]) }}</span>
      </div>
    </div>
    <p v-if="petMappedLabel" class="reader-notice"><strong>MRI 对应的 PET 位置</strong> {{ petMappedLabel }}</p>
    <p v-if="outsideLinkedRange" class="reader-notice">当前 MRI 定位点超出 PET 层面范围，可独立切换 PET 层面。</p>
    <p v-if="metadata && !metadata.mri_full_fov" class="reader-notice">当前只能读取分析时保存的 MRI 区域。</p>
    <p v-if="metadata && !hasMriOverlay" class="reader-notice">当前 MRI 无可用的热力图叠加位置。</p>
    <p v-if="nativePet && !hasPetTransform" class="reader-notice">PET 可以独立切层。当前结果缺少可用于联动的空间变换。</p>
    <p v-if="hasMriOverlay && metadata?.empty_signal" class="reader-notice">前列腺内无可显示的正摄取值。</p>
    <p v-if="showOriginalReading && originalReading" class="reader-notice"><RouterLink :to="originalReading">打开原始影像阅片</RouterLink></p>
    <p v-if="notice" class="reader-notice">{{ notice }}</p>

    <section class="targets" aria-labelledby="psma-targets-title">
      <div class="targets-heading">
        <h4 id="psma-targets-title">靶点坐标</h4>
        <span v-if="targetLoading" role="status">正在计算靶点</span>
        <span v-else-if="visibleTargets.length">{{ visibleTargets.length }} 个靶点 · LPS 坐标，单位 mm</span>
      </div>
      <div v-if="targetError" class="target-error" role="status">
        {{ targetError }}
        <ElButton v-if="canRetryTargets" link type="primary" @click="emit('retryTargets')">重试靶点定位</ElButton>
      </div>
      <div v-if="visibleTargets.length" class="target-table">
        <table>
          <thead><tr><th scope="col">靶点</th><th scope="col">MRI 层面</th><th scope="col">MRI LPS (X, Y, Z)</th><th scope="col">PET LPS (X, Y, Z)</th><th scope="col">峰值</th><th scope="col">体积 (mm³)</th></tr></thead>
          <tbody>
            <tr v-for="target in visibleTargets" :key="target.id" :class="{ selected: target.id === selectedId }">
              <th scope="row"><button type="button" class="target-link" :aria-pressed="target.id === selectedId" :disabled="!psmaSliceLabel(mriSlices, mriTargetSlice(target))" @click="selectTarget(target)">{{ target.id }}</button></th>
              <td>{{ psmaSliceLabel(mriSlices, mriTargetSlice(target)) || '—' }}</td>
              <td>{{ formatCoordinates(target.target_lps_mm) }}</td>
              <td>{{ formatCoordinates(target.pet_lps_mm) }}</td>
              <td>{{ formatValue(target.peak_value) }}</td>
              <td>{{ formatValue(target.volume_mm3) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <p v-else-if="!targetLoading && !targetError" class="reader-notice">暂无可定位靶点。</p>
    </section>
  </section>
</template>

<style scoped>
.region-viewer { box-sizing: border-box; padding: 16px clamp(10px, 2vw, 22px) 20px; color: #1d2c40; font-size: 13px; }
.region-toolbar, .toolbar-title, .layer-tools, .legend-label, .targets-heading, .target-error { display: flex; align-items: center; gap: 10px; }
.region-toolbar, .legend-label { justify-content: space-between; }
.region-toolbar, .layer-tools, .legend-label { flex-wrap: wrap; }
.region-toolbar { margin-bottom: 12px; }
.toolbar-title h3, .targets-heading h4 { margin: 0; font-size: 16px; font-weight: 600; }
.layer-tools .el-checkbox, .overlay-settings .el-checkbox { margin: 0; }
.overlay-settings { display: grid; gap: 4px; }
.opacity-control { display: flex; align-items: center; gap: 5px; color: #465d77; }
.opacity-control input { width: 70px; margin: 0; accent-color: #245d94; }
.region-planes { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; gap: 12px; }
.legend { width: min(100%, 440px); margin: 12px 0 0 auto; color: #596a7e; font-size: 12px; }
.legend-label { gap: 5px 10px; }
.legend-title { display: flex; flex-wrap: wrap; align-items: baseline; gap: 3px 8px; }
.legend-title strong { color: #344b63; font-weight: 600; }
.legend-title small { font-size: 11px; }
.range-modes { display: inline-flex; padding: 2px; border-radius: 6px; background: #edf2f7; }
.range-modes button { padding: 3px 7px; border: 0; border-radius: 4px; background: transparent; color: #52687e; font: inherit; cursor: pointer; }
.range-modes button[aria-pressed='true'] { background: #fff; box-shadow: 0 1px 2px #1e293b23; color: #204b78; }
.color-scale { height: 7px; margin: 6px 0 4px; border-radius: 2px; }
.legend-ticks { display: flex; justify-content: space-between; font-variant-numeric: tabular-nums; }
.reader-notice { margin: 7px 0 0; color: #596a7e; font-size: 12px; }
.targets { margin-top: 16px; }
.targets-heading { flex-wrap: wrap; margin-bottom: 8px; }
.targets-heading span { color: #596a7e; }
.target-error { color: #a82d35; }
.target-table { overflow-x: auto; border: 1px solid #dbe4ee; border-radius: 6px; }
.target-table table { width: 100%; border-collapse: collapse; text-align: left; font-variant-numeric: tabular-nums; white-space: nowrap; }
.target-table td, .target-table th { padding: 7px 12px; border-bottom: 1px solid #e6edf3; }
.target-table thead { background: #f3f7fb; color: #344b63; }
.target-table tbody tr:last-child > * { border-bottom: 0; }
.target-table .selected { background: #edf6ff; }
.target-link { padding: 2px 0; border: 0; background: transparent; color: #245d94; font: inherit; font-weight: 600; cursor: pointer; }
.target-link:disabled { color: #596a7e; cursor: default; }
@media (max-width: 640px) { .region-planes { grid-template-columns: minmax(0, 1fr); } }
</style>
