<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, ref, watch } from 'vue'
import { readingApi, type ReadingKind, type ReadingSource } from '../api/reading'
import { analysisAxis } from '../utils/analysisRanges'
import type { ReadingProbe } from '../utils/reading/types'
import { originalDicomSlice } from '../utils/reading/probeMetadata'
import { prostateRangeCaption, useProstateRange } from '../utils/reading/prostateRange'
import DwiFrameControl from './reading/DwiFrameControl.vue'

const props = defineProps<{ examinationId: number; jobId: number; modality?: ReadingKind }>()
const Viewport = defineAsyncComponent(() => import('./reading/ReadingViewport.vue'))
const viewport = ref<InstanceType<typeof Viewport>>()
const sources = ref<ReadingSource[]>([]), kind = ref(''), index = ref(1), total = ref(1)
const opacity = ref(.4), zones = ref(['wg', 'pz', 'tz']), error = ref(''), loading = ref(false), ready = ref(false)
const frameIndex = ref<number>(), imageBusy = ref(false)
const labels: Record<string, string> = { t2w: 'T2WI', dwi: 'DWI', adc: 'ADC', ct: 'CT', pet: 'PET', other: '其他影像' }
const source = computed(() => sources.value.find(item => item.kind === kind.value) || null)
const prostateRange = useProstateRange(() => source.value, () => ready.value)
const rangeCaption = computed(() => prostateRangeCaption(prostateRange.value, source.value?.image.geometry))
const probe = ref<ReadingProbe | null>(null)
const originalSlice = computed(() => originalDicomSlice(source.value, probe.value))
const visibleMasks = computed(() => source.value?.masks.filter(mask => zones.value.includes(mask.zone)).map(mask => mask.id || mask.zone) || [])
let version = 0
watch(() => [props.examinationId, props.jobId, props.modality], async () => {
  const token = ++version
  error.value = ''; sources.value = []; kind.value = ''; ready.value = false; loading.value = true
  try {
    const catalog = await readingApi.catalog(props.examinationId, props.jobId, undefined, props.modality ? [props.modality] : undefined)
    if (token !== version) return
    sources.value = catalog.sources.map(item => ({ ...item, editable: false }))
    kind.value = sources.value[0]?.kind || ''
    if (!sources.value.length) error.value = catalog.warnings[0] || '暂无可查看的结果影像'
  } catch (cause) { if (token === version) error.value = (cause as Error).message }
  finally { if (token === version) loading.value = false }
}, { immediate: true })
watch(source, current => {
  ready.value = false; error.value = ''; index.value = 1; frameIndex.value = undefined; probe.value = null
  total.value = analysisAxis(current?.image.geometry)?.count || current?.image.shape[2] || 1
})
function position(native: number) {
  const axis = analysisAxis(source.value?.image.geometry)
  index.value = axis?.reverse ? axis.count - native : native + 1
}
function loaded(value: { index: number; slices: number; frameIndex: number }) {
  total.value = value.slices; position(value.index); frameIndex.value = value.frameIndex; error.value = ''; ready.value = true
}
function jump(value: number | undefined) {
  if (!ready.value || value === undefined || !Number.isInteger(value) || value < 1 || value > total.value) return
  const axis = analysisAxis(source.value?.image.geometry)
  viewport.value?.setSlice(axis?.reverse ? axis.count - value : value - 1)
}
onBeforeUnmount(() => { version++ })
</script>

<template>
  <div class="result-viewer">
    <div class="controls">
      <div class="result-series">
        <ElRadioGroup v-model="kind">
          <ElRadioButton v-for="view in sources" :key="view.id" :value="view.kind">
            {{ view.stage === 'segmentation' && view.kind === 'ct' ? 'CT 定位参考掩膜' : labels[view.kind] }}
          </ElRadioButton>
        </ElRadioGroup>
        <span v-if="rangeCaption" class="range-caption" :title="rangeCaption.title">{{ rangeCaption.label }}</span>
      </div>
      <DwiFrameControl :source="source" :frame-index="frameIndex" :disabled="!ready || imageBusy" @select="viewport?.setFrame($event)" />
      <ElCheckboxGroup v-if="source?.masks.length" v-model="zones">
        <ElCheckbox v-for="mask in source.masks" :key="mask.zone" :value="mask.zone">{{ mask.label }}</ElCheckbox>
      </ElCheckboxGroup>
    </div>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <div class="canvas" v-loading="loading">
      <Viewport v-if="source" ref="viewport" :source="source" :prostate-range="prostateRange" layout="axial" tool="navigate" :zone="1" :brush-size="5" :opacity="opacity" :visible-zones="zones" :visible-mask-ids="visibleMasks" :show-grid="false" :color-map="source.kind === 'pet' ? 'pet-hot' : 'grayscale'" @ready="loaded" @position="position" @probe="probe = $event" @loading="imageBusy = $event" @error="error = $event; ready = false" />
    </div>
    <div class="sliders">
      <div class="slice-number"><label>从头到脚层序</label><ElInputNumber v-if="ready" :model-value="index" :min="1" :max="total" :controls="false" @update:model-value="jump" /><span v-else>—</span><span>/ {{ total }}</span><span v-if="originalSlice">原始层号 {{ originalSlice.instance }}</span></div>
      <div><label>Mask 透明度</label><ElSlider v-model="opacity" :min="0" :max="1" :step=".05" /></div>
    </div>
  </div>
</template>

<style scoped>
.result-series{display:flex;align-items:center;flex-wrap:wrap;gap:8px 12px}.range-caption{color:#276b64;font-size:12px;font-variant-numeric:tabular-nums}
.slice-number{flex-wrap:wrap}.slice-number>label,.slice-number>span{white-space:nowrap}
.result-viewer{margin-top:20px}.controls{display:flex;flex-wrap:wrap;justify-content:space-between;gap:16px}.canvas{margin:16px 0;background:#101722;min-height:300px;height:clamp(200px, 45dvh, 520px);display:flex;align-items:stretch;justify-content:center;border-radius:8px;overflow:hidden}.canvas> :deep(.cpu-reading-canvas){flex:1}.sliders{display:grid;grid-template-columns:2fr 1fr;gap:32px}.slice-number{display:flex;align-items:center;gap:12px}.slice-number .el-input-number{width:90px}label,p,.slice-number span{font-size:13px;color:#718096}@media(max-width:700px){.sliders{grid-template-columns:1fr;gap:16px}.canvas{height:clamp(200px, 38dvh, 360px);min-height:200px}.controls :deep(.el-radio-group){display:flex;flex-wrap:wrap}.controls :deep(.el-checkbox-group){display:flex;flex-wrap:wrap;gap:8px}}
</style>
