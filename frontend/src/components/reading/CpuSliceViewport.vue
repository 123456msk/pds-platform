<template>
  <div ref="container" class="cpu-reading-canvas" :class="{ 'is-editing': editing, 'is-active': active && hovered, 'window-expanded': fallbackExpanded }" @pointerenter="hovered = true; emit('activate')" @pointerleave="hovered = false" @pointerdown.capture="emit('activate')">
    <canvas ref="canvas" class="viewport-surface" tabindex="-1" :class="{ 'can-drag-mask': overMoveGroup && moveGroupIds?.length }" aria-label="影像视窗"
      @contextmenu.prevent @pointerdown="pointerDown" @pointermove="pointerMove" @pointerup="pointerUp"
      @pointercancel="pointerCancel" @lostpointercapture="pointerCancel" @pointerleave="pointerLeave" @wheel.prevent="wheel" />
    <template v-if="volume && geometry">
      <div class="plane-title">
        <div v-if="planeOptions?.length" class="plane-options" role="group" aria-label="切面">
          <button v-for="plane in planeOptions" :key="plane.axis" type="button"
            :aria-pressed="sliceAxis === plane.axis" @click="emit('selectPlane', plane.axis)">{{ plane.label }}</button>
        </div>
        <span v-else class="plane-name">{{ geometry.title }}</span>
        <span v-if="sliderStartDirection" class="slider-direction" aria-hidden="true">{{ sliderStartDirection }}</span>
        <div class="plane-position-track">
          <input class="plane-position" type="range" min="0" :max="volume.originalDimensions[sliceAxis] - 1" :value="requestedDisplaySlice" :aria-label="`${geometry.title}位置`" :aria-valuetext="targetSliceLabel" @input="setDisplaySlice(Number(($event.target as HTMLInputElement).value))" />
          <div v-if="prostateRangeGuide" class="prostate-range-track" aria-hidden="true"><i :style="prostateRangeGuide" /></div>
        </div>
        <span v-if="physicalPosition" class="slider-direction" aria-hidden="true">{{ physicalPosition.positionLabel }}</span>
        <span v-if="numericPreview" class="move-preview-label">平移预览</span>
        <span class="position-value" :title="positionText">{{ positionText }}</span>
        <ViewportMaximizeButton :expanded="expanded" :label="maximizeLabel" @click="toggleWindow" />
      </div>
      <span class="direction direction-top">{{ geometry.top }}</span><span class="direction direction-bottom">{{ geometry.bottom }}</span>
      <span class="direction direction-left">{{ geometry.left }}</span><span class="direction direction-right">{{ geometry.right }}</span>
    </template>
    <div v-if="!volume" class="canvas-message"><span v-if="busy" class="loading-ring" />{{ message }}</div>
    <div v-else-if="busy && readsRemotePlanes()" class="slice-quality" role="status">正在加载所选切片…</div>
    <div v-else-if="volume.preview" class="slice-quality" role="status">只读影像预览</div>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import ViewportMaximizeButton from './ViewportMaximizeButton.vue'
import type { ProstateSliceRange, ReadingSource } from '../../api/reading'
import { remoteViewKey, createReadingSession, createStagedReadingSession, type ReadingSession } from '../../utils/reading/loadVolume'
import { usesServerPlanes } from '../../utils/reading/readingContext'
import { rasterizeSlice, sliceGeometry } from '../../utils/reading/cpuSliceRenderer'
import { getMaskDraft, LEGACY_MASK_ID, markSourceMasksSaved, sourceMaskChanges, sourceMaskDirty } from '../../utils/reading/maskDrafts'
import { applyExternalEdits } from '../../utils/reading/externalMasks'
import { ensureReadingCrosshair, getReadingCrosshair, getSliceViewState, setReadingCrosshair, setSliceViewState, sourceViewVersion, persistRemoteView, recoverRemoteView, type ReadingCrosshair } from '../../utils/reading/readingViewState'
import type { ReadingPreview, ReadingProbe, ReadingVolume, VoxelChange } from '../../utils/reading/types'
import { maskFileState, maskWorkingSource, branchMaskFileHistory, undoMaskFileOperation, redoMaskFileOperation, type MaskMovePreview } from '../../utils/reading/maskFiles'
import { movingMaskIds, translateMask } from '../../utils/reading/maskTranslation'
import { slicePhysicalPosition, sliceProbeSample, nativeToDisplay, displayToNative } from '../../utils/reading/spatialNavigation'
import { headToFootAxis, headToFootSlice, sliceHeadToFootAxis } from '../../utils/reading/headToFoot'

const props = withDefaults(defineProps<{
  source: ReadingSource | null
  moveGroupIds?: string[]
  prostateRange?: ProstateSliceRange | null
  layout: 'axial' | 'mpr'
  tool: 'navigate' | 'pan' | 'zoom' | 'window' | 'brush' | 'erase' | 'mask-move'
  zone: 1 | 2 | 3
  brushSize: number
  opacity: number
  visibleZones: string[]
  sliceAxis?: 0 | 1 | 2
  planeOptions?: { label: string; axis: 0 | 1 | 2 }[]
  selectedMaskId?: string
  visibleMaskIds?: string[]
  maskColors?: Record<string, string>
  showGrid?: boolean
  colorMap?: 'grayscale' | 'pet-hot'
  orientationVerified?: boolean
  active?: boolean
  canMaximize?: boolean
  maximized?: boolean
}>(), { brushSize: 8, opacity: 0.35, sliceAxis: 2, showGrid: true, active: true, orientationVerified: true })
const emit = defineEmits<{
  groupOffset: [delta: ReadingCrosshair]
  selectPlane: [axis: 0 | 1 | 2]
  ready: [value: { slices: number; index: number; min: number; max: number; volumeCount: number; frameIndex: number; windowCenter: number; windowWidth: number; planeTitle: string; preview?: ReadingPreview; editableAvailable: boolean; mode: 'volume' | 'slice' }]
  display: [value: { windowCenter: number; windowWidth: number; planeTitle: string }]
  position: [index: number]
  changed: [dirty: boolean]
  error: [message: string]
  loading: [busy: boolean]
  progress: [loadedBytes: number]
  activate: []
  toggleMaximize: []
  notice: [message: string]
  probe: [value: ReadingProbe]
}>()
const hovered = ref(false)
const container = ref<HTMLDivElement>(), canvas = ref<HTMLCanvasElement>()
const nativeFullscreen = ref(false), fallbackExpanded = ref(false)
const expanded = computed(() => props.canMaximize ? !!props.maximized : nativeFullscreen.value || fallbackExpanded.value)
const maximizeLabel = computed(() => props.canMaximize ? (expanded.value ? '还原四窗口' : '放大当前窗口')
  : (expanded.value ? '退出全屏' : '全屏显示当前窗口'))
function syncFullscreen() { nativeFullscreen.value = !!container.value && document.fullscreenElement === container.value }
function escapeExpanded(event: KeyboardEvent) { if (event.key === 'Escape') fallbackExpanded.value = false }
async function toggleWindow() {
  if (props.canMaximize) { emit('toggleMaximize'); return }
  if (fallbackExpanded.value) { fallbackExpanded.value = false; return }
  if (nativeFullscreen.value) { await document.exitFullscreen(); return }
  const element = container.value
  if (!element) return
  if (document.fullscreenEnabled && element.requestFullscreen) {
    try { await element.requestFullscreen(); return } catch { /* Embedded viewers may deny native fullscreen. */ }
  }
  fallbackExpanded.value = true
}
const volume = shallowRef<ReadingVolume | null>(null)
const geometry = computed(() => {
  const data=volume.value;if(!data)return null
  if(props.orientationVerified)return sliceGeometry(data)
  return {a:data.spacing[0],b:0,c:0,d:data.spacing[1],width:data.dimensions[0]*data.spacing[0],height:data.dimensions[1]*data.spacing[1],title:`切面 ${props.sliceAxis+1}`,top:'',bottom:'',right:'',left:''}
})
const crosshair = computed(() => props.source ? getReadingCrosshair(props.source.id).value : null)
const fileState = computed(() => props.source ? maskFileState(props.source.id) : null)
const numericPreview = computed(() => fileState.value?.preview.value?.origin === 'numeric')
const generic = computed(() => Boolean(props.source?.masks.some(mask => mask.id)))
const maskId = computed(() => generic.value ? props.selectedMaskId || props.source?.masks[0]?.id || '' : LEGACY_MASK_ID)
const draft = computed(() => props.source && maskId.value ? getMaskDraft(props.source.id, maskId.value) : null)
const selectedLabels = computed(() => generic.value ? volume.value?.maskLayers?.find(layer => layer.id === maskId.value)?.pixels : volume.value?.labels)
const editableAvailable = computed(() => Boolean(props.source?.editable && selectedLabels.value && !volume.value?.preview))
const editing = computed(() => editableAvailable.value && !busy.value && !fileState.value?.busy.value && !numericPreview.value && (props.tool === 'brush' || props.tool === 'erase' || props.tool === 'mask-move'))
const busy = ref(false), message = ref('请选择影像序列')
const sliceIndex = ref(0), currentFrame = ref(0)
const physicalPosition = computed(() => volume.value && props.orientationVerified ? slicePhysicalPosition(volume.value) : null)
const sliderStartDirection = computed(() => physicalPosition.value
  ? ({ S: 'I', A: 'P', L: 'R' } as const)[physicalPosition.value.positionLabel] : '')
const reversed = computed(() => physicalPosition.value?.reversed ?? false)
const requestedDisplaySlice = computed(() => nativeToDisplay(requestedSlice.value, volume.value?.originalDimensions[props.sliceAxis] ?? 1, reversed.value))
const positionText = computed(() => physicalPosition.value ? `${physicalPosition.value.positionLabel}: ${physicalPosition.value.positionMm.toFixed(3)} mm` : `IJK: ${sliceIndex.value}`)
const headToFootOrder = computed(() => props.orientationVerified && volume.value
  ? props.source?.image.geometry ? headToFootAxis(props.source.image.geometry) : sliceHeadToFootAxis(volume.value, props.sliceAxis) : undefined)
const prostateRangeGuide = computed(() => {
  const extent = props.prostateRange, order = headToFootOrder.value
  const count = volume.value?.originalDimensions[props.sliceAxis]
  if (!extent?.range || !order || count !== order.count || extent.count !== count || extent.axis !== order.axis || extent.axis !== props.sliceAxis) return null
  const { start, end } = extent.range
  if (start > end || !headToFootSlice(start, order) || !headToFootSlice(end, order)) return null
  const left = nativeToDisplay(reversed.value ? end : start, count, reversed.value)
  return { left: `${100 * left / count}%`, width: `${100 * (end - start + 1) / count}%` }
})
const targetSliceLabel = computed(() => {
  const ordinal = props.sliceAxis === headToFootOrder.value?.axis && headToFootSlice(requestedSlice.value, headToFootOrder.value)
  return `目标切片第 ${ordinal ? ordinal.index : requestedDisplaySlice.value + 1} 层`
})
const windowCenter = ref(0), windowWidth = ref(1)
let session: ReadingSession | null = null, controller: AbortController | null = null
const readsRemotePlanes = () => session?.readsRemotePlanes === true
let mounted = false, generation = 0, renderRequest = 0, sliceTimer = 0
let probeRequest = 0, hoverPoint: [number, number] | null = null
let usedDicomDecoder = false, currentSourceIsDicom = false
let lastSourceId = '', persistedKey = ''
let loadedAxis = props.sliceAxis
let viewVersion = 0
const requestedSlice = ref(0)
let requestedFrame = 0
let loadingSelection: { frame: number; slice?: number } | null = null
let observer: ResizeObserver | null = null
let raster: HTMLCanvasElement | null = null, rgba: ImageData | null = null, rasterDirty = false
let zoom = 1, pan: [number, number] = [0, 0]
let dragging: { pointerId: number; x: number; y: number; mode: typeof props.tool | 'group-move'; start?: [number,number]; initialOffset?: ReadingCrosshair; history?: ReturnType<typeof getMaskDraft>['history']; coverage?: ProstateSliceRange } | null = null
const overMoveGroup = ref(false)
let focusGroupRequested = false
let focusRead: AbortController | null = null
let previewSession:ReadingSession|null=null,previewData:ReadingVolume|null=null,previewLoading=false,previewQueued=false,previewVersion=0,loadedFileRevision=0,previewSessionKey=''
const sliceCache = new Map<string, ReadingVolume>()
const dwiWindows = new Map<number, { center: number; width: number }>()
const MAX_SLICE_CACHE_BYTES = 32 * 1024 * 1024

function publishProbe() {
  const data = volume.value, source = props.source, position = physicalPosition.value
  if (!data || !source || !position) return
  const axes = [0, 1, 2].filter(axis => axis !== props.sliceAxis), strides = data.preview?.strides ?? [1, 1, 1]
  const local = hoverPoint ? imagePoint(...hoverPoint) : axes.map((axis, index) =>
    (crosshair.value?.[axis] ?? (data.originalDimensions[axis] - 1) / 2) / strides[index]) as [number, number]
  if (!local) return
  const sample = sliceProbeSample(data, props.sliceAxis, local), order = headToFootOrder.value
  emit('probe', { sourceId: source.id, planeTitle: geometry.value!.title, axis: props.sliceAxis,
    ...sample, spacing: position.spacing,
    positionLabel: position.positionLabel, positionMm: position.positionMm,
    windowCenter: windowCenter.value, windowWidth: windowWidth.value, frameIndex: currentFrame.value,
    hovered: hoverPoint !== null, headToFootAxis: order?.axis,
    headToFoot: sample.inside && order ? headToFootSlice(sample.ijk[order.axis], order) : null })
}
function requestProbe() {
  if (!mounted || probeRequest) return
  probeRequest = requestAnimationFrame(() => { probeRequest = 0; publishProbe() })
}
function pointerLeave() { hoverPoint = null; overMoveGroup.value = false; requestProbe() }

function requestRender(recolor = false) {
  rasterDirty ||= recolor
  if (!mounted || renderRequest) return
  renderRequest = requestAnimationFrame(() => {
    renderRequest = 0
    try { draw() } catch (error) { emit('error', error instanceof Error ? error.message : '切片显示失败') }
  })
}
function draw() {
  const surface = canvas.value, data = volume.value, orientation = geometry.value
  if (!surface || !data || !orientation || !container.value) return
  const cssWidth = Math.max(1, container.value.clientWidth), cssHeight = Math.max(1, container.value.clientHeight - 28)
  const ratio = Math.min(window.devicePixelRatio || 1, 2, Math.sqrt(4_194_304 / (cssWidth * cssHeight)))
  const width = Math.max(1, Math.round(cssWidth * ratio)), height = Math.max(1, Math.round(cssHeight * ratio))
  if (surface.width !== width || surface.height !== height) { surface.width = width; surface.height = height }
  const context = surface.getContext('2d', { alpha: false })
  if (!context) throw new Error('浏览器无法创建二维影像画布，请关闭其他阅片标签后重试')
  if (!raster) raster = document.createElement('canvas')
  if (raster.width !== data.dimensions[0] || raster.height !== data.dimensions[1] || !rgba) {
    raster.width = data.dimensions[0]; raster.height = data.dimensions[1]
    rgba = new ImageData(raster.width, raster.height); rasterDirty = true
  }
  if (rasterDirty) {
    rasterizeSlice(movePreviewVolume(data), rgba.data, windowCenter.value, windowWidth.value, props.opacity, props.visibleZones, props.visibleMaskIds, props.maskColors, props.colorMap)
    const rasterContext = raster.getContext('2d', { alpha: false })
    if (!rasterContext) throw new Error('浏览器无法创建切片缓存，请重试')
    rasterContext.putImageData(rgba, 0, 0); rasterDirty = false
  }
  context.setTransform(1, 0, 0, 1, 0, 0); context.fillStyle = '#070d16'; context.fillRect(0, 0, width, height)
  const scale = Math.min(cssWidth / Math.max(1, orientation.width), cssHeight / Math.max(1, orientation.height)) * 0.88 * zoom
  context.setTransform(ratio, 0, 0, ratio, (cssWidth / 2 + pan[0]) * ratio, (cssHeight / 2 + pan[1]) * ratio)
  context.transform(scale * orientation.a, scale * orientation.b, scale * orientation.c, scale * orientation.d, 0, 0)
  context.translate(-raster.width / 2, -raster.height / 2)
  context.imageSmoothingEnabled = false
  context.drawImage(raster, 0, 0)
  drawMaskBounds(context, scale, ratio, cssWidth, cssHeight, orientation)
  if (props.showGrid) {
    const axes = [0, 1, 2].filter(axis => axis !== props.sliceAxis), strides = data.preview?.strides ?? [1, 1, 1]
    const cx = crosshair.value ? crosshair.value[axes[0]] / strides[0] : (raster.width - 1) / 2
    const cy = crosshair.value ? crosshair.value[axes[1]] / strides[1] : (raster.height - 1) / 2
    const project = (x: number, y: number) => [cssWidth / 2 + pan[0] + scale * (orientation.a * (x - raster!.width / 2) + orientation.c * (y - raster!.height / 2)), cssHeight / 2 + pan[1] + scale * (orientation.b * (x - raster!.width / 2) + orientation.d * (y - raster!.height / 2))]
    const ends = [project(cx + 0.5, 0), project(cx + 0.5, raster.height), project(0, cy + 0.5), project(raster.width, cy + 0.5)]
    context.setTransform(ratio, 0, 0, ratio, 0, 0); context.strokeStyle = 'rgba(255,255,255,.65)'; context.lineWidth = 1; context.setLineDash([3, 3]); context.beginPath()
    context.moveTo(ends[0][0], ends[0][1]); context.lineTo(ends[1][0], ends[1][1]); context.moveTo(ends[2][0], ends[2][1]); context.lineTo(ends[3][0], ends[3][1]); context.stroke(); context.setLineDash([])
  }
  requestProbe()
}
type MaskBounds = [number, number, number, number]
const boundsCache = new WeakMap<Uint8Array, { revision: number; bounds: MaskBounds | null }>()
function layerBounds(data: ReadingVolume, id: string): MaskBounds | null {
  const pixels = generic.value ? data.maskLayers?.find(layer => layer.id === id)?.pixels : data.labels
  if (!pixels || !props.source) return null
  const revision = getMaskDraft(props.source.id, id).revision.value + (fileState.value?.revision.value ?? 0)
  const cached=boundsCache.get(pixels)
  if(cached?.revision===revision)return cached.bounds
  const width=data.dimensions[0],height=data.dimensions[1]
  let left=width,top=height,right=-1,bottom=-1
  for(let i=0;i<pixels.length;i++)if(pixels[i]){const x=i%width,y=Math.floor(i/width);left=Math.min(left,x);right=Math.max(right,x);top=Math.min(top,y);bottom=Math.max(bottom,y)}
  const bounds:MaskBounds|null=right<0?null:[left,top,right+1,bottom+1]
  boundsCache.set(pixels,{revision,bounds});return bounds
}
function selectedBounds(): MaskBounds | null {
  return volume.value ? layerBounds(volume.value, maskId.value) : null
}
function groupBounds(data: ReadingVolume, ids: string[]): MaskBounds | null {
  let bounds: MaskBounds | null = null
  for (const id of generic.value ? ids : [LEGACY_MASK_ID]) {
    const layer = layerBounds(data, id)
    if (!layer) continue
    bounds = bounds ? [Math.min(bounds[0], layer[0]), Math.min(bounds[1], layer[1]),
      Math.max(bounds[2], layer[2]), Math.max(bounds[3], layer[3])] : layer
  }
  return bounds
}
async function focusSelectedGroup() {
  const ids = props.moveGroupIds, source = props.source, data = volume.value, extent = props.prostateRange
  if (!focusGroupRequested || !ids?.length || !source || !data || busy.value || !session) return
  if (groupBounds(data, ids) || fileState.value?.preview.value) { focusGroupRequested = false; return }
  if (!extent?.range) return
  focusGroupRequested = false
  const { axis, range, occupied_counts: counts } = extent
  let slice = Math.round((range.start + range.end) / 2)
  if (counts) for (let i = range.start; i <= range.end; i++) if (counts[i] > counts[slice]) slice = i
  if (axis === props.sliceAxis) { setSlice(slice); return }
  // An off-centre sagittal/coronal view needs the in-plane coordinate as well.
  // Read one occupied axial layer and position the cursor on actual mask tissue.
  const controller = new AbortController(), anchor = crosshair.value
  focusRead = controller
  try {
    const plane = await session.load({ mode: 'slice', sliceAxis: axis, sliceIndex: slice, frameIndex: data.frameIndex,
      maxPixelBytes: 16 * 1024 * 1024, maxTextureDimension: 4096 }, controller.signal)
    if (controller.signal.aborted || volume.value !== data || crosshair.value !== anchor || fileState.value?.preview.value || plane.preview) return
    applyExternalEdits(source, plane); applyDrafts(plane)
    const bounds = groupBounds(plane, ids)
    if (!bounds) return
    const width = plane.dimensions[0], cx = (bounds[0] + bounds[2] - 1) / 2, cy = (bounds[1] + bounds[3] - 1) / 2
    const layers = plane.maskLayers?.filter(layer => ids.includes(layer.id)).map(layer => layer.pixels) ?? (plane.labels ? [plane.labels] : [])
    let nearest = -1, best = Infinity
    for (let y = bounds[1]; y < bounds[3]; y++) for (let x = bounds[0]; x < bounds[2]; x++) {
      const index = x + width * y, distance = (x - cx) ** 2 + (y - cy) ** 2
      if (distance < best && layers.some(layer => layer[index])) { nearest = index; best = distance }
    }
    if (nearest < 0) return
    const axes = [0,1,2].filter(value => value !== axis), point: ReadingCrosshair = [0,0,0]
    point[axis] = slice; point[axes[0]] = nearest % width; point[axes[1]] = Math.floor(nearest / width)
    setReadingCrosshair(source.id, point)
  } catch { /* The group remains selected and its box appears on every occupied slice. */ }
  finally { if (focusRead === controller) focusRead = null }
}
function displayedMoveBounds(): MaskBounds | null {
  const data = volume.value, move = fileState.value?.preview.value, ids = props.moveGroupIds
  if (!data || !editableAvailable.value || (!ids?.length && !move && props.tool !== 'mask-move')) return null
  const input = move ? movePreviewInput(data, move) : data
  const bounds = input && groupBounds(input, move?.ids ?? (ids?.length ? ids : [maskId.value]))
  if (!bounds) return null
  const axes = [0, 1, 2].filter(axis => axis !== props.sliceAxis)
  const dx = move?.delta[axes[0]] ?? 0, dy = move?.delta[axes[1]] ?? 0
  let [left, top, right, bottom] = [bounds[0] + dx, bounds[1] + dy, bounds[2] + dx, bounds[3] + dy]
  left = Math.max(left, 0); top = Math.max(top, 0)
  right = Math.min(right, data.dimensions[0]); bottom = Math.min(bottom, data.dimensions[1])
  return left < right && top < bottom ? [left, top, right, bottom] : null
}
function hitMoveGroup(point: [number, number] | null) {
  if (!props.moveGroupIds?.length || !point || busy.value) return false
  const bounds = displayedMoveBounds()
  return !!bounds && point[0] + .5 >= bounds[0] && point[0] + .5 <= bounds[2]
    && point[1] + .5 >= bounds[1] && point[1] + .5 <= bounds[3]
}
function drawMaskBounds(context:CanvasRenderingContext2D,scale:number,ratio:number,width:number,height:number,orientation:NonNullable<typeof geometry.value>){
  const data = volume.value, bounds = displayedMoveBounds()
  if (!data || !bounds) return
  const [left, top, right, bottom] = bounds
  const project=(x:number,y:number)=>[width/2+pan[0]+scale*(orientation.a*(x-data.dimensions[0]/2)+orientation.c*(y-data.dimensions[1]/2)),height/2+pan[1]+scale*(orientation.b*(x-data.dimensions[0]/2)+orientation.d*(y-data.dimensions[1]/2))]
  const corners=[project(left,top),project(right,top),project(right,bottom),project(left,bottom)]
  context.save();context.setTransform(ratio,0,0,ratio,0,0);context.strokeStyle='#74d4ff';context.lineWidth=1.5;context.setLineDash([5,3]);context.beginPath();corners.forEach((point,index)=>index?context.lineTo(point[0],point[1]):context.moveTo(point[0],point[1]));context.closePath();context.stroke();context.setLineDash([]);context.fillStyle='#74d4ff';for(const point of corners)context.fillRect(point[0]-2.5,point[1]-2.5,5,5);context.restore()
}
function setDisplaySlice(index:number){if(volume.value)setSlice(displayToNative(index,volume.value.originalDimensions[props.sliceAxis],reversed.value))}
function cancelMove(event?:KeyboardEvent){
  if(event?.key!=='Escape'||!dragging)return
  if(dragging.mode==='group-move'){pointerUp();return}
  if(dragging.mode==='mask-move'){event.preventDefault();event.stopImmediatePropagation();pointerCancel()}
}
function pointerCancel(event?: PointerEvent) {
  if (event && event.pointerId !== dragging?.pointerId) return
  if (dragging?.mode === 'mask-move' && props.source) clearDragPreview(props.source.id)
  pointerUp()
}
function clearDragPreview(sourceId: string) {
  const current = maskFileState(sourceId).preview
  if (current.value && current.value.origin !== 'numeric') current.value = null
}
function movePreviewInput(data: ReadingVolume, move: MaskMovePreview): ReadingVolume | null {
  const normal = move.delta[props.sliceAxis]
  if (!normal) return data
  const input = previewData
  if (!input || input.sliceIndex !== (data.sliceIndex ?? 0) - normal) return null
  return !generic.value || move.ids.every(id => input.maskLayers?.some(layer => layer.id === id)) ? input : null
}
function movePreviewVolume(data:ReadingVolume):ReadingVolume {
  const move=fileState.value?.preview.value
  if(!move)return data
  const axes=[0,1,2].filter(axis=>axis!==props.sliceAxis),dx=move.delta[axes[0]],dy=move.delta[axes[1]]
  const native=movePreviewInput(data,move)
  const shift=(input?:Uint8Array)=>{const output=new Uint8Array(data.pixels.length);if(!input)return output;const nx=data.dimensions[0],ny=data.dimensions[1];for(let y=Math.max(0,dy);y<Math.min(ny,ny+dy);y++){const left=Math.max(0,dx),right=Math.min(nx,nx+dx);if(right>left)output.set(input.subarray(left-dx+nx*(y-dy),right-dx+nx*(y-dy)),left+nx*y)}return output}
  if(!generic.value)return{...data,labels:shift(native?.labels)}
  return{...data,maskLayers:data.maskLayers?.map(layer=>move.ids.includes(layer.id)?{...layer,pixels:shift(native?.maskLayers?.find(item=>item.id===layer.id)?.pixels)}:layer)}
}
async function updateMovePreview(){
  const move=fileState.value?.preview.value,data=volume.value,source=props.source
  if(!move||!data||!source)return
  const slice=(data.sliceIndex??0)-move.delta[props.sliceAxis]
  requestRender(true)
  if(!move.delta[props.sliceAxis]||slice<0||slice>=data.originalDimensions[props.sliceAxis]){previewData=null;return}
  const cached = move.origin === 'numeric' ? sliceCache.get(`${data.frameIndex}:${slice}`) : undefined
  if (cached) { applyExternalEdits(source, cached); applyDrafts(cached); previewData = cached; return }
  if(previewLoading){previewQueued=true;return}
  previewLoading=true;previewQueued=false
  const key=JSON.stringify([source.id,move.ids,fileState.value?.revision.value])
  if(key!==previewSessionKey){previewSession?.dispose();previewSession=null;previewData=null;previewSessionKey=key;previewVersion++}
  const version=previewVersion
  try{
    if(!previewSession){const working=maskWorkingSource(source),masks=working.masks.filter(mask=>move.ids.includes(mask.id||mask.zone));previewSession=createStagedReadingSession({image:masks[0],masks})}
    const result=await previewSession.load({mode:'slice',sliceAxis:props.sliceAxis,sliceIndex:slice,frameIndex:0,maxPixelBytes:16*1024*1024},new AbortController().signal)
    const currentMove = fileState.value?.preview.value, currentData = volume.value
    if(version!==previewVersion||source.id!==props.source?.id||!currentMove||!currentData
      ||(currentData.sliceIndex??0)-currentMove.delta[props.sliceAxis]!==slice)return
    applyExternalEdits(source,result);applyDrafts(result);previewData=result;requestRender(true)
  }catch{/* The native committed masks remain available if an intermediate preview is superseded. */}
  finally{previewLoading=false;if(previewQueued){previewQueued=false;void updateMovePreview()}}
}
function reloadMaskFiles(){
  if(!props.source||!volume.value)return
  generation++;controller?.abort();session?.dispose();previewSession?.dispose();previewSession=null;previewData=null;previewVersion++;sliceCache.clear();session=createStagedReadingSession(maskWorkingSource(props.source));void loadDisplay(currentFrame.value,requestedSlice.value)
}
function rememberSlice(data: ReadingVolume) {
  const key = `${data.frameIndex}:${data.sliceIndex}`
  sliceCache.delete(key); sliceCache.set(key, data)
  const bytesOf = (entry: ReadingVolume) => entry.pixels.byteLength + (entry.labels?.byteLength ?? 0) + (entry.maskLayers?.reduce((sum, layer) => sum + layer.pixels.byteLength, 0) ?? 0)
  let bytes = [...sliceCache.values()].reduce((sum, entry) => sum + bytesOf(entry), 0)
  for (const [oldKey, old] of sliceCache) {
    if ((bytes <= MAX_SLICE_CACHE_BYTES && sliceCache.size <= 24) || sliceCache.size <= 1) break
    if (key === oldKey) continue
    bytes -= bytesOf(old); sliceCache.delete(oldKey)
  }
}
function emitReady() {
  const data = volume.value
  if (!data) return
  emit('ready', { slices: data.originalDimensions[props.sliceAxis], index: sliceIndex.value, min: data.min, max: data.max,
    volumeCount: data.volumeCount, frameIndex: currentFrame.value, windowCenter: windowCenter.value,
    windowWidth: windowWidth.value, planeTitle: geometry.value!.title, preview: data.preview, editableAvailable: editableAvailable.value, mode: 'slice' })
}
function imageWindow(data: ReadingVolume) {
  return { center: (data.windowLow + data.windowHigh) / 2, width: Math.max(1, data.windowHigh - data.windowLow) }
}
function defaultWindow(source: ReadingSource, data: ReadingVolume) {
  return source.kind === 'ct' ? { center: 75, width: 350 } : imageWindow(data)
}
function calibratedSlice(source: ReadingSource, data: ReadingVolume): ReadingVolume {
  const intensity = source.image.intensity
  if (source.kind !== 'ct' || intensity?.space !== 'ct_raw') return data
  const { slope = 1, intercept = 0 } = intensity
  if (slope === 1 && intercept === 0) return data
  const toHU = (value: number) => value * slope + intercept
  return { ...data, pixels: Float64Array.from(data.pixels, toHU),
    min: toHU(data.min), max: toHU(data.max), windowLow: toHU(data.windowLow), windowHigh: toHU(data.windowHigh) }
}
async function loadDisplay(frame = 0, slice?: number, initial = false) {
  if (!session || !props.source) return
  const serial = ++generation
  controller?.abort(); controller = new AbortController(); window.clearTimeout(sliceTimer); sliceTimer = 0
  const currentController = controller, currentSession = session, source = props.source
  loadingSelection = { frame, slice }
  busy.value = true; emit('loading', true)
  message.value = initial && !usesServerPlanes(source) ? '正在准备本地影像…' : '正在加载所选切片…'
  pointerCancel()
  try {
    usedDicomDecoder ||= Boolean(source.image.dicomFiles?.length)
    const cached = slice !== undefined ? sliceCache.get(`${frame}:${slice}`) : undefined
    const loaded = cached ?? await currentSession.load({ mode: 'slice', sliceAxis: props.sliceAxis, frameIndex: frame,
      sliceIndex: slice, maxPixelBytes: 16 * 1024 * 1024, maxTextureDimension: 4096 }, currentController.signal,
      progress => {
        if (serial !== generation || currentController.signal.aborted) return
        message.value = `已准备 ${(progress.loaded / (1024 * 1024)).toFixed(1)} MB · 正在读取切面`
        emit('progress', progress.loaded)
      })
    if (serial !== generation || currentController.signal.aborted) return
    const data = cached ?? calibratedSlice(source, loaded)
    applyExternalEdits(source, data)
    applyDrafts(data)
    if (!volume.value || initial) {
      if (source.kind === 'dwi') dwiWindows.clear()
      const saved = getSliceViewState(lastSourceId, props.sliceAxis)
      const display = saved ?? defaultWindow(source, data)
      windowCenter.value = display.center
      windowWidth.value = display.width
      zoom = saved?.zoom ?? 1; pan = saved?.pan ? [...saved.pan] : [0, 0]
    } else if (source.kind === 'dwi' && data.frameIndex !== currentFrame.value) {
      dwiWindows.set(currentFrame.value, { center: windowCenter.value, width: windowWidth.value })
      const display = dwiWindows.get(data.frameIndex) ?? imageWindow(data)
      windowCenter.value = display.center
      windowWidth.value = display.width
    }
    volume.value = data; currentFrame.value = data.frameIndex; sliceIndex.value = data.sliceIndex ?? 0; loadedFileRevision = fileState.value?.revision.value ?? 0
    if (initial) {
      requestedSlice.value = ensureReadingCrosshair(source.id, data.originalDimensions)[props.sliceAxis]
      requestedFrame = currentFrame.value
    }
    rememberSlice(data)
    await nextTick()
    if (serial !== generation || currentController.signal.aborted) return
    rasterDirty = true; draw(); emitReady(); emit('position', sliceIndex.value); emit('changed', sourceMaskDirty(source.id))
  } catch (error) {
    if (serial !== generation || (error instanceof DOMException && error.name === 'AbortError')) return
    message.value = error instanceof Error ? error.message : '影像加载失败'
    if (volume.value) { requestedSlice.value = sliceIndex.value; requestedFrame = currentFrame.value; updateCrosshairAxis(sliceIndex.value); emitReady() }
    emit('error', message.value)
  } finally {
    if (serial === generation) {
      loadingSelection = null
      busy.value = false; emit('loading', false)
      if (volume.value && (requestedSlice.value !== sliceIndex.value || requestedFrame !== currentFrame.value)) scheduleSelection()
    }
  }
}
function saveNavigation() {
  rememberViewState()
  if (volume.value && lastSourceId && viewVersion === sourceViewVersion(lastSourceId)) persistRemoteView(lastSourceId, persistedKey)
}
async function loadSource() {
  const retainedFrame = lastSourceId === props.source?.id && loadedAxis !== props.sliceAxis ? currentFrame.value : undefined
  saveNavigation()
  loadedAxis = props.sliceAxis
  if(lastSourceId)clearDragPreview(lastSourceId)
  generation++; controller?.abort(); window.clearTimeout(sliceTimer); sliceTimer = 0; pointerUp()
  const nextSourceIsDicom = Boolean(props.source?.image.dicomFiles?.length)
  if (currentSourceIsDicom && !nextSourceIsDicom) releaseDicomDecoder()
  currentSourceIsDicom = nextSourceIsDicom
  session?.dispose(); session = null; previewSession?.dispose(); previewSession=null; previewData=null; previewVersion++; sliceCache.clear(); volume.value = null; rgba = null
  if (raster) { raster.width = 1; raster.height = 1 }
  if (canvas.value) { canvas.value.width = 1; canvas.value.height = 1 }
  requestedSlice.value = 0; requestedFrame = 0; emit('changed', props.source ? sourceMaskDirty(props.source.id) : false)
  hoverPoint = null
  lastSourceId = props.source?.id || ''
  persistedKey = props.source ? remoteViewKey(props.source.image) : ''
  recoverRemoteView(lastSourceId, persistedKey)
  viewVersion = sourceViewVersion(lastSourceId)
  if (!props.source) { busy.value = false; emit('loading', false); message.value = '请选择影像序列'; return }
  try {
    const saved = getSliceViewState(lastSourceId, props.sliceAxis), size = props.source.image.shape[props.sliceAxis]
    const input = maskWorkingSource(props.source)
    session = usesServerPlanes(props.source) ? createReadingSession(input) : createStagedReadingSession(input)
    await loadDisplay(retainedFrame ?? saved?.frame ?? 0, crosshair.value?.[props.sliceAxis] ?? saved?.index ?? (size > 0 ? Math.floor(size / 2) : undefined), true)
  }
  catch (error) { busy.value = false; emit('loading', false); message.value = error instanceof Error ? error.message : '影像加载失败'; emit('error', message.value) }
}
function setSlice(index: number) {
  if (!volume.value || !Number.isFinite(index)) return
  requestedSlice.value = Math.max(0, Math.min(volume.value.originalDimensions[props.sliceAxis] - 1, Math.round(index)))
  updateCrosshairAxis(requestedSlice.value)
  scheduleSelection()
}
function updateCrosshairAxis(index: number) {
  if (!props.source || !volume.value) return
  const point = [...ensureReadingCrosshair(props.source.id, volume.value.originalDimensions)] as ReadingCrosshair
  point[props.sliceAxis] = index; setReadingCrosshair(props.source.id, point)
}
function getCrosshair(): ReadingCrosshair | null { return crosshair.value ? [...crosshair.value] : null }
function setCrosshair(point: ReadingCrosshair) { if (props.source && volume.value) { ensureReadingCrosshair(props.source.id, volume.value.originalDimensions); setReadingCrosshair(props.source.id, point) } }
function scheduleSelection() {
  if (!session) return
  const remote = session.readsRemotePlanes
  if (busy.value && loadingSelection && (requestedFrame !== loadingSelection.frame || requestedSlice.value !== loadingSelection.slice)) {
    // Finish a local plane while the user scrolls, then read the latest target.
    // Cancel old network requests and superseded diffusion/time frames.
    if (!remote && requestedFrame === loadingSelection.frame) return
    controller?.abort(); generation++; loadingSelection = null; busy.value = false; emit('loading', false)
  }
  if (busy.value || sliceTimer) return
  if (requestedFrame === currentFrame.value && requestedSlice.value === sliceIndex.value) return
  if (!remote) { void loadDisplay(requestedFrame, requestedSlice.value); return }
  sliceTimer = window.setTimeout(() => { sliceTimer = 0; if (!busy.value && (requestedFrame !== currentFrame.value || requestedSlice.value !== sliceIndex.value)) void loadDisplay(requestedFrame, requestedSlice.value) }, 16)
}
function scrollSlice(delta: number) { setSlice(requestedSlice.value + delta * (reversed.value ? -1 : 1)) }
function setFrame(frame: number) {
  if (!volume.value || !Number.isInteger(frame) || frame < 0 || frame >= volume.value.volumeCount || frame === requestedFrame) return
  requestedFrame = frame; scheduleSelection()
}
function setWindow(center: number, width: number) {
  if (!Number.isFinite(center) || !Number.isFinite(width)) return
  width = Math.max(0.001, width)
  if (windowCenter.value === center && windowWidth.value === width) return
  windowCenter.value = center; windowWidth.value = width; requestRender(true)
  emit('display', { windowCenter: center, windowWidth: windowWidth.value, planeTitle: geometry.value?.title ?? '轴位' })
}
function resetCamera() { zoom = 1; pan = [0, 0]; requestRender() }
function autoWindow() {
  if (!volume.value) return
  const display = imageWindow(volume.value)
  setWindow(display.center, display.width)
}
function reset() {
  if (!volume.value || !props.source) return
  resetCamera()
  const display = defaultWindow(props.source, volume.value)
  setWindow(display.center, display.width)
  setSlice(Math.floor(volume.value.originalDimensions[props.sliceAxis] / 2))
}
function localPoint(event: PointerEvent): [number, number] {
  const rect = canvas.value!.getBoundingClientRect(); return [event.clientX - rect.left, event.clientY - rect.top]
}
function pointerDown(event: PointerEvent) {
  if (!volume.value || !canvas.value || dragging) return
  const [x, y] = localPoint(event), point = imagePoint(x, y)
  const mode = event.button === 1 || event.button === 2 ? 'pan' : hitMoveGroup(point) ? 'group-move' : props.tool
  if ((mode === 'brush' || mode === 'erase' || mode === 'mask-move') && !editing.value) return
  hoverPoint = [x, y]; requestProbe()
  if(mode==='mask-move'){
    const point=imagePoint(x,y),bounds=selectedBounds()
    if(!point||!bounds||point[0]<bounds[0]-3||point[0]>bounds[2]+3||point[1]<bounds[1]-3||point[1]>bounds[3]+3)return
  }
  canvas.value.setPointerCapture(event.pointerId)
  dragging = { pointerId: event.pointerId, mode, x, y, history: draft.value?.history,
    coverage: mode === 'mask-move' ? props.prostateRange ?? undefined : undefined }; event.preventDefault()
  if (mode === 'group-move') {
    canvas.value.focus({ preventScroll: true })
    dragging.start = point!
    dragging.initialOffset = [...(fileState.value?.preview.value?.delta ?? [0,0,0])] as ReadingCrosshair
  }
  else if (mode === 'brush' || mode === 'erase') { if (brushAt(x, y, mode)) publishBrushChanges() }
  else if (mode === 'navigate') locateAt(x, y)
  else if(mode==='mask-move'&&props.source&&fileState.value){try{dragging.start=imagePoint(x,y)??undefined;fileState.value.preview.value={ids:movingMaskIds(props.source,props.selectedMaskId||''),delta:[0,0,0],axis:props.sliceAxis}}catch(error){pointerUp();emit('error',error instanceof Error?error.message:'请选择掩膜')}}
}
/** Invert the same physical plane matrix used by draw(), including flips and obliquity. */
function imagePoint(x: number, y: number): [number, number] | null {
  const data = volume.value, orientation = geometry.value
  if (!data || !orientation || !container.value) return null
  const w = Math.max(1, container.value.clientWidth), h = Math.max(1, container.value.clientHeight - 28)
  const scale = Math.min(w / Math.max(1, orientation.width), h / Math.max(1, orientation.height)) * .88 * zoom
  const px = (x - w / 2 - pan[0]) / scale, py = (y - h / 2 - pan[1]) / scale, determinant = orientation.a * orientation.d - orientation.b * orientation.c
  if (Math.abs(determinant) < 1e-12) return null
  return [(orientation.d * px - orientation.c * py) / determinant + data.dimensions[0] / 2 - .5, (-orientation.b * px + orientation.a * py) / determinant + data.dimensions[1] / 2 - .5]
}
function locateAt(x: number, y: number) {
  const data = volume.value, local = imagePoint(x, y)
  if (!props.source || !data || !local) return
  if (local[0] < -.5 || local[1] < -.5 || local[0] > data.dimensions[0] - .5 || local[1] > data.dimensions[1] - .5) return
  const point = [...ensureReadingCrosshair(props.source.id, data.originalDimensions)] as ReadingCrosshair
  const axes = [0, 1, 2].filter(axis => axis !== props.sliceAxis), strides = data.preview?.strides ?? [1, 1, 1]
  point[axes[0]] = local[0] * strides[0]; point[axes[1]] = local[1] * strides[1]
  setReadingCrosshair(props.source.id, point)
}
function brushAt(x: number, y: number, mode: 'brush' | 'erase') {
  const data = volume.value, local = imagePoint(x, y)
  const labels = selectedLabels.value, entry = draft.value
  if (!data || !labels || !entry || !local || !editing.value) return false
  const [cx, cy] = local
  const radius = Math.max(0.5, props.brushSize / 2)
  const nx = data.dimensions[0], ny = data.dimensions[1]
  let changed = false
  const applyVoxel = (ix: number, iy: number) => {
    const index = ix + nx * iy, previous = labels[index]
    let value = previous
    if (generic.value) value = mode === 'erase' ? 0 : 1
    else if (mode === 'erase') { if (props.zone === 1) value = 0; else if (previous === props.zone) value = 1 }
    else if (props.zone !== 1 || previous === 0) value = props.zone
    if (value !== previous) {
      entry.history.writeGlobal(globalIndex(index, data), previous, value)
      labels[index] = value
      changed = true
    }
  }
  // A small eraser can miss every voxel centre on coarse grids even when the
  // pointer is visibly over a mask pixel. Always include the pixel it points to.
  if (mode === 'erase' && cx >= -0.5 && cy >= -0.5 && cx < nx - 0.5 && cy < ny - 0.5) {
    applyVoxel(Math.round(cx), Math.round(cy))
  }
  for (let iy = Math.max(0, Math.ceil(cy - radius / data.spacing[1])); iy <= Math.min(ny - 1, Math.floor(cy + radius / data.spacing[1])); iy++) {
    for (let ix = Math.max(0, Math.ceil(cx - radius / data.spacing[0])); ix <= Math.min(nx - 1, Math.floor(cx + radius / data.spacing[0])); ix++) {
      if (((ix - cx) * data.spacing[0]) ** 2 + ((iy - cy) * data.spacing[1]) ** 2 > radius ** 2) continue
      applyVoxel(ix, iy)
    }
  }
  return changed
}
function publishBrushChanges() {
  if(props.source)branchMaskFileHistory(props.source.id)
  if(draft.value)draft.value.revision.value++
  requestRender(true); emit('changed', props.source ? sourceMaskDirty(props.source.id) : false)
}
function pointerMove(event: PointerEvent) {
  if (!volume.value || !canvas.value) return
  if (dragging && dragging.pointerId !== event.pointerId) return
  const [x, y] = localPoint(event)
  hoverPoint = [x, y]; requestProbe()
  if (!dragging) { overMoveGroup.value = !!props.moveGroupIds?.length && hitMoveGroup(imagePoint(x, y)); return }
  const dx = x - dragging.x, dy = y - dragging.y
  if (dragging.mode === 'brush' || dragging.mode === 'erase') {
    const steps = Math.max(1, Math.ceil(Math.hypot(dx, dy) / 2))
    let changed = false
    for (let step = 1; step <= steps; step++) changed = brushAt(dragging.x + dx * step / steps, dragging.y + dy * step / steps, dragging.mode) || changed
    if (changed) publishBrushChanges()
  } else if (dragging.mode === 'pan') { pan = [pan[0] + dx, pan[1] + dy]; requestRender() }
  else if (dragging.mode === 'zoom') { zoom = Math.max(0.1, Math.min(30, zoom * Math.exp(-dy / 180))); requestRender() }
  else if (dragging.mode === 'window') {
    const sensitivity = Math.max(0.01, windowWidth.value / 300)
    setWindow(windowCenter.value + dy * sensitivity, Math.max(0.001, windowWidth.value + dx * sensitivity))
  } else if (dragging.mode === 'navigate') locateAt(x, y)
  else if ((dragging.mode === 'group-move' || dragging.mode === 'mask-move') && dragging.start) {
    const local = imagePoint(x, y)
    if (!local) return
    const delta: ReadingCrosshair = [...(dragging.initialOffset ?? [0,0,0])]
    const axes = [0,1,2].filter(axis => axis !== props.sliceAxis)
    for (const [index, axis] of axes.entries()) {
      const limit = volume.value.originalDimensions[axis]
      delta[axis] = Math.max(-limit, Math.min(limit, delta[axis] + Math.round(local[index] - dragging.start[index])))
    }
    if (dragging.mode === 'group-move') emit('groupOffset', delta)
    else if (fileState.value?.preview.value) fileState.value.preview.value = { ...fileState.value.preview.value, delta }
  }
  else return
  dragging.x = x; dragging.y = y
}
function pointerUp(event?: PointerEvent) {
  if (!dragging || (event && event.pointerId !== dragging.pointerId)) return
  const previous = dragging; dragging = null
  if (canvas.value?.hasPointerCapture(previous.pointerId)) canvas.value.releasePointerCapture(previous.pointerId)
  const move = fileState.value?.preview.value
  if(previous.mode==='mask-move'&&props.source&&move&&move.origin!=='numeric'){const delta=[...move.delta] as [number,number,number];void translateMask(props.source,props.selectedMaskId||'',delta,undefined,previous.coverage).then(result=>{if(result.clippedVoxels)emit('notice',`已平移掩膜，${result.clippedVoxels} 个体素移出图像边界，可撤销恢复`);emit('changed',props.source?sourceMaskDirty(props.source.id):false)}).catch(error=>emit('notice',error instanceof Error?error.message:'掩膜平移失败'));return}
  rememberViewState();previous.history?.commit(); emit('changed', props.source ? sourceMaskDirty(props.source.id) : false)
}
function wheel(event: WheelEvent) {
  if (!volume.value) return
  emit('activate')
  if (event.ctrlKey) { zoom = Math.max(0.1, Math.min(30, zoom * Math.exp(-event.deltaY / 500))); requestRender() }
  else scrollSlice(Math.sign(event.deltaY))
}
function undo() { if (editableAvailable.value && !busy.value && !fileState.value?.busy.value && draft.value) { if(draft.value.history.canUndo)draft.value.history.undo();else if(props.source)undoMaskFileOperation(props.source.id);draft.value.revision.value++; emit('changed', props.source ? sourceMaskDirty(props.source.id) : false) } }
function redo() { if (editableAvailable.value && !busy.value && !fileState.value?.busy.value && draft.value) { if(draft.value.history.canRedo)draft.value.history.redo();else if(props.source)redoMaskFileOperation(props.source.id);draft.value.revision.value++; emit('changed', props.source ? sourceMaskDirty(props.source.id) : false) } }
function getChanges(): VoxelChange[] { return draft.value?.history.getChanges() ?? [] }
function getMaskChanges() { return props.source ? sourceMaskChanges(props.source.id) : {} }
function markSaved(mask?: string) { if (props.source) markSourceMasksSaved(props.source.id, mask); emit('changed', props.source ? sourceMaskDirty(props.source.id) : false) }
function globalIndex(local: number, data: ReadingVolume) {
  const axis = props.sliceAxis, axes = [0, 1, 2].filter(value => value !== axis), point = [0, 0, 0]
  point[axis] = data.sliceIndex ?? 0; point[axes[0]] = local % data.dimensions[0]; point[axes[1]] = Math.floor(local / data.dimensions[0])
  return point[0] + data.originalDimensions[0] * (point[1] + data.originalDimensions[1] * point[2])
}
function localIndex(global: number, data: ReadingVolume) {
  const nx = data.originalDimensions[0], ny = data.originalDimensions[1]
  const point = [global % nx, Math.floor(global / nx) % ny, Math.floor(global / (nx * ny))]
  const axis = data.sliceAxis ?? props.sliceAxis
  if (point[axis] !== (data.sliceIndex ?? 0)) return -1
  const axes = [0, 1, 2].filter(value => value !== axis)
  const strides = data.preview?.strides ?? [1, 1, 1]
  if (point[axes[0]] % strides[0] || point[axes[1]] % strides[1]) return -1
  return point[axes[0]] / strides[0] + data.dimensions[0] * (point[axes[1]] / strides[1])
}
function applyDrafts(data: ReadingVolume) {
  if (!props.source) return
  const layers = generic.value
    ? data.maskLayers?.map(layer => ({ id: layer.id, pixels: layer.pixels })) ?? []
    : data.labels ? [{ id: LEGACY_MASK_ID, pixels: data.labels }] : []
  for (const layer of layers) for (const [index, value] of getMaskDraft(props.source.id, layer.id).history.valuesForPlane(data.originalDimensions, data.sliceAxis ?? props.sliceAxis, data.sliceIndex ?? 0)) {
    const local = localIndex(index, data)
    if (local >= 0 && local < layer.pixels.length) layer.pixels[local] = value
  }
}
function exportScreenshot(): string | undefined { if (!volume.value) return; draw(); return canvas.value?.toDataURL('image/png') }
function releaseDicomDecoder() {
  if (usedDicomDecoder) void import('../../utils/reading/externalDicom').then(module => module.releaseIdleDicomWorkers()).catch(() => undefined)
}
function rememberViewState() {
  // An obsolete viewport can unmount after a catalogue invalidated its old grid.
  if(lastSourceId&&volume.value&&viewVersion===sourceViewVersion(lastSourceId))setSliceViewState(lastSourceId,loadedAxis,{index:sliceIndex.value,frame:currentFrame.value,center:windowCenter.value,width:windowWidth.value,zoom,pan:[...pan]})
}
watch([() => props.source, () => props.sliceAxis], () => { if (mounted) void loadSource() })
watch(() => [props.opacity, props.colorMap, ...props.visibleZones, ...(props.visibleMaskIds ?? []), JSON.stringify(props.maskColors)], () => requestRender(true))
watch(crosshair, (point, previous) => {
  if (!point || !volume.value || props.source?.id !== lastSourceId) return
  requestedSlice.value = point[props.sliceAxis]; scheduleSelection()
  // The drawn slice publishes its probe when it is ready. Normal-axis changes
  // alone leave the probe on the displayed image unchanged while loading.
  if (!point.some((coordinate, axis) => axis !== props.sliceAxis && coordinate !== previous?.[axis])) return
  if (props.showGrid) requestRender()
  else requestProbe()
})
watch(() => draft.value?.revision.value, () => { if (volume.value) { if((fileState.value?.revision.value??0)===loadedFileRevision){applyDrafts(volume.value);requestRender(true)}emit('changed', props.source ? sourceMaskDirty(props.source.id) : false) } })
watch(()=>fileState.value?.revision.value,()=>{if(mounted)reloadMaskFiles();emit('changed',props.source?sourceMaskDirty(props.source.id):false)})
watch(()=>fileState.value?.preview.value,move=>{if(move)void updateMovePreview();else{previewData=null;if((fileState.value?.revision.value??0)===loadedFileRevision)requestRender(true)}})
watch(() => volume.value?.sliceIndex, () => { if (numericPreview.value) void updateMovePreview() })
watch(() => props.selectedMaskId, () => { requestRender(); if(props.source)clearDragPreview(props.source.id);previewSession?.dispose();previewSession=null;previewData=null;previewSessionKey='';previewVersion++;pointerUp();emitReady() })
watch(() => props.tool, () => { pointerCancel();requestRender() })
watch(() => props.moveGroupIds, ids => {
  if (dragging?.mode === 'group-move') pointerUp()
  focusRead?.abort()
  focusGroupRequested = !!ids?.length && (!props.canMaximize || props.active)
  void focusSelectedGroup()
  requestRender()
}, { immediate: true })
watch([() => props.prostateRange, busy], () => { void focusSelectedGroup() })
watch(() => props.showGrid, () => requestRender())
watch(() => props.active, active => { if (active) requestProbe() })
watch(()=>[sliceIndex.value,currentFrame.value,windowCenter.value,windowWidth.value],rememberViewState)
onMounted(() => {
  document.addEventListener('fullscreenchange', syncFullscreen)
  window.addEventListener('keydown', escapeExpanded)
  window.addEventListener('pagehide', saveNavigation)
  window.addEventListener('keydown',cancelMove,true)
  mounted = true; observer = new ResizeObserver(() => requestRender())
  if (container.value) observer.observe(container.value)
  void loadSource()
})
onBeforeUnmount(() => {
  focusRead?.abort()
  document.removeEventListener('fullscreenchange', syncFullscreen)
  window.removeEventListener('keydown', escapeExpanded)
  window.removeEventListener('keydown',cancelMove,true)
  window.removeEventListener('pagehide', saveNavigation)
  saveNavigation()
  if(lastSourceId)clearDragPreview(lastSourceId)
  mounted = false; generation++; controller?.abort(); window.clearTimeout(sliceTimer); observer?.disconnect(); pointerUp()
  if (renderRequest) cancelAnimationFrame(renderRequest)
  if (probeRequest) cancelAnimationFrame(probeRequest)
  session?.dispose(); session = null; previewSession?.dispose();previewSession=null;previewVersion++;sliceCache.clear();volume.value = null;rgba = null
  if (raster) { raster.width = 1; raster.height = 1; raster = null }
  if (canvas.value) { canvas.value.width = 1; canvas.value.height = 1 }
  releaseDicomDecoder()
})
defineExpose({ setSlice, scrollSlice, getCrosshair, setCrosshair, setWindow, autoWindow, reset, resetCamera, undo, redo, getChanges, getMaskChanges, markSaved, setFrame, exportScreenshot })
</script>

<style scoped>
.cpu-reading-canvas { position: relative; width: 100%; height: 100%; min-height: 240px; background: #070d16; overflow: hidden; border: 1px solid #233148; box-sizing: border-box; }
.cpu-reading-canvas.is-active { border-color:#74c8ff;box-shadow:inset 0 0 0 1px #74c8ff;z-index:1 }.cpu-reading-canvas.is-active .plane-title{box-shadow:inset 0 0 0 99px #ffffff12;color:#fff}
.is-editing .viewport-surface { cursor: crosshair; }
.viewport-surface.can-drag-mask { cursor: move; }
.viewport-surface { display:block;position:absolute;top:28px;left:0;width:100%;height:calc(100% - 28px);touch-action:none;outline:none; }
.plane-title, .direction { text-shadow:0 1px 2px #000,1px 0 2px #000; }
.plane-title { position:absolute;top:0;left:0;right:0;height:28px;display:flex;align-items:center;gap:8px;padding:0 8px;background:#302027;color:#b7727d;font-weight:600;font-size:11px; }
.plane-name{white-space:nowrap;flex-shrink:0}.plane-position-track{position:relative;display:flex;align-items:center;flex:1;min-width:24px;height:100%}.plane-position{display:block;width:100%;min-width:0;height:4px;margin:0;accent-color:#d86974;cursor:pointer}
.move-preview-label{flex-shrink:0;color:#8de1ff;font-weight:500;white-space:nowrap}
.plane-options{display:inline-flex;align-items:center;gap:2px;flex:none}
.plane-options button{border:1px solid transparent;border-radius:3px;background:transparent;color:#c3d2e2;font:inherit;white-space:nowrap;line-height:18px;padding:0 4px;cursor:pointer}
.plane-options button[aria-pressed=true]{border-color:#7196b7;background:#24445c;color:white}
.plane-options button:hover{background:#294153;color:white}
.position-value {
  flex: 0 0 min(16ch, 30%);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  text-align: right;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
  font-weight: 400;
  color: #c2b2b5;
}
.prostate-range-track{position:absolute;inset:auto 5px 4px;height:3px;pointer-events:none}
.prostate-range-track i{position:absolute;height:100%;min-width:2px;border-radius:2px;background:#62d5c5}
.cpu-reading-canvas.window-expanded{position:fixed;inset:0;width:100vw;height:100dvh;z-index:2200}
.slider-direction{flex:none;color:#e4edf6;font:600 11px/1 monospace}
.direction { pointer-events:none;position:absolute;color:#b7cde1;font:600 12px/1 monospace; }
.direction-top,.direction-bottom{left:50%;transform:translateX(-50%)}
.direction-top{top:36px}.direction-bottom{bottom:8px}
.direction-left,.direction-right{top:calc(50% + 14px);transform:translateY(-50%)}
.direction-left{left:12px}.direction-right{right:12px}
.canvas-message { position: absolute; inset: 0; display: flex; flex-direction: column; gap: 14px; align-items: center; justify-content: center; background: #0a111bee; color: #a8bad0; font-size: 14px; text-align: center; padding: 36px; }
.loading-ring { width: 28px; height: 28px; border: 2px solid #27394e; border-top-color: #65a8dc; border-radius: 50%; animation: spin .8s linear infinite; }
.slice-quality { position:absolute;right:12px;bottom:12px;display:flex;align-items:center;gap:8px;padding:6px 9px;border-radius:4px;background:#0a111be6;color:#d4dfec;font-size:11px;pointer-events:none }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
