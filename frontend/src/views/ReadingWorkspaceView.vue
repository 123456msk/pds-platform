<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch, shallowRef, markRaw } from 'vue'
import { onBeforeRouteLeave, onBeforeRouteUpdate, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, RefreshRight } from '@element-plus/icons-vue'
import ReadingCasePicker from '../components/reading/ReadingCasePicker.vue'
import ReadingSeriesPicker from '../components/reading/ReadingSeriesPicker.vue'
import ReadingPatientImagesDialog from '../components/reading/ReadingPatientImagesDialog.vue'
import ReadingViewport from '../components/reading/ReadingViewport.vue'
import DwiFrameControl from '../components/reading/DwiFrameControl.vue'
import ReadingDataProbe from '../components/reading/ReadingDataProbe.vue'
import type { ReadingProbe, Vec3 } from '../utils/reading/types'
import { readingApi, type MaskSaveResult, type ProstateSliceRange, type ReadingCatalog, type ReadingStage, type ReadingImage, type ReadingSource } from '../api/reading'
import { prepareExternalImages, disposeExternalImages } from '../utils/reading/externalImport'
import { buildExternalImportPlan, applyExternalImportPlan, externalGeometry, saveExternalEdits, saveExternalMaskEdits, snapshotExternalMaskEdits, restoreExternalMaskEdits, type ExternalImportRow } from '../utils/reading/externalMasks'
import { useAuthStore } from '../stores/auth'
import { useReadingSessionStore } from '../stores/readingSession'
import { cleanupStaleNiftiFiles } from '../utils/reading/niftiCache'
import { getMaskDraft, LEGACY_MASK_ID, markSourceMasksSaved, sourceMaskChanges, sourceMaskDirty, sourceMaskPatch } from '../utils/reading/maskDrafts'
import { recordEditingState } from '../utils/recordEditing'
import { getSourceColorMap, setSourceColorMap } from '../utils/reading/displayPreferences'
import type { ReadingColorMap } from '../utils/reading/colorMaps'
import { maskFileState,discardMaskFiles,cleanupStaleMaskWorkFiles,releaseMaskWorkFiles, type MaskMovePreview } from '../utils/reading/maskFiles'
import { applySavedSourceLineage, initialMaskId, persistedReadingSource, readingEntryMode, revealAddedLocalMasks } from '../utils/reading/readingContext'
import { randomId } from '../utils/randomId'
import { createEmptyMaskFile } from '../utils/reading/maskHeader'
import { editedPatientMaskFiles, movingMaskIds, translateMask } from '../utils/reading/maskTranslation'
import { exportLocalWorkspace } from '../utils/reading/workspacePersistence'
import { saveLocalSourceMasks } from '../utils/reading/localMaskPersistence'
import { pickLocalFiles, pickLocalDirectory, droppedLocalFiles, MaskSaveNeedsGesture, supportsLocalMaskSourceSave } from '../utils/reading/localFileAccess'
import { getReadingCrosshair, setReadingCrosshair, readingViewSnapshot, restoreReadingViewSnapshot } from '../utils/reading/readingViewState'
import { canLinkSources, sourceGeometry, voxelToWorld, worldToVoxel, referenceGeometry } from '../utils/reading/spatialNavigation'
import { canReuseReadingImage, sourceRevision, sourceIsStale } from '../utils/reading/sourceRevision'
import { glandSliceLimits, prostateRangeCaption, useProstateRange, workingProstateRange } from '../utils/reading/prostateRange'
import { headToFootAxis } from '../utils/reading/headToFoot'
import type { ExternalGeometry } from '../utils/reading/externalMasks'
const recordReadonly = recordEditingState.readonly

const route = useRoute(), router = useRouter()
const auth = useAuthStore()
const localSession = useReadingSessionStore()
const examinationId = computed(() => Number(route.params.examinationId || route.query.examinationId || 0))
const external = computed(() => !examinationId.value)
const canWriteLocalMaskFiles = supportsLocalMaskSourceSave()
const resultReview = computed(() => !external.value && !!route.query.jobId)
const entryMode = computed(() => readingEntryMode(external.value, route.query.mode, route.query.jobId))
const entryReturnTo = ref('')
const returnTarget = computed(() => {
  const value = entryReturnTo.value || (typeof route.query.returnTo === 'string' ? route.query.returnTo : '')
  return /^\/(?!\/)/.test(value) && !value.split('?')[0].endsWith('/reading') ? value : external.value ? '/' : resultReview.value ? basePath.value + '/analysis' : basePath.value
})
const localMaskInput = ref<HTMLInputElement>()
const creatingMask = ref(false)
const remoteCatalog = ref<ReadingCatalog>()
const catalog = computed<ReadingCatalog | undefined>(() => external.value ? {
  examination_id: 0, patient_id: 0, patient_name: '外部影像', exam_number: '本地阅片', sources: localSession.sources, warnings: localSession.warnings,
} : remoteCatalog.value)
const selectedId = ref(external.value ? localSession.selectedId : ''), compareId = ref('')
const loading = ref(false), saving = ref(false), error = ref('')
const seriesPicker = ref(false), patientImagesDialog = ref(false)
const additionalSources = shallowRef<ReadingSource[]>([])
function addPatientSources(items:ReadingSource[]){additionalSources.value=[...new Map([...additionalSources.value,...items].map(item=>[item.id,item])).values()];if(remoteCatalog.value)remoteCatalog.value={...remoteCatalog.value,sources:[...new Map([...remoteCatalog.value.sources,...items].map(item=>[item.id,item])).values()]};if(!selectedId.value)selectedId.value=items[0]?.id||'';if(!compareId.value)compareId.value=items.find(item=>item.id!==selectedId.value)?.id||''}
function chooseSeries(ids: number[]) { void router.replace({ query: { ...route.query, seriesIds: ids.join(',') } }) }
const viewport = ref<InstanceType<typeof ReadingViewport>>()
const compareViewport = ref<InstanceType<typeof ReadingViewport>>(), activeWindow = ref<'primary'|'compare'>('primary')
const source = computed(() => catalog.value?.sources.find(item => item.id === selectedId.value) || null)
const compareSource = computed(() => {
  const found = catalog.value?.sources.find(item => item.id === compareId.value)
  return found ? { ...found, editable: false } : null
})
const probe = shallowRef<ReadingProbe | null>(null)
const probeSource = computed(() => catalog.value?.sources.find(item => item.id === probe.value?.sourceId) || null)
function probeChanged(value: ReadingProbe) {
  if (value.sourceId !== source.value?.id && (layout.value !== 'compare' || value.sourceId !== compareSource.value?.id)) return
  const activeSource = activeWindow.value === 'compare' ? compareSource.value : source.value
  if (layout.value === 'compare' && !value.hovered && value.sourceId !== activeSource?.id) return
  probe.value = value
}
watch(() => [source.value?.id, source.value && sourceRevision(source.value), compareSource.value?.id], () => { probe.value = null })
const initialLayout = route.query.layout
const layout = ref<'axial' | 'mpr' | 'compare'>(
  !external.value && (initialLayout === 'axial' || initialLayout === 'compare') ? initialLayout : 'mpr',
)
const stageLabels: Record<ReadingStage, string> = { original: '原始影像', segmentation: '分割结果', alignment: '对齐结果', prediction: '预测参考影像' }
const modalityLabels: Record<string, string> = { t2w: 'T2WI', dwi: 'DWI', adc: 'ADC', ct: 'CT', pet: 'PET', other: '影像' }
const groups = computed(() => (Object.keys(stageLabels) as ReadingStage[]).map(stage => ({
  stage, label: stageLabels[stage], items: catalog.value?.sources.filter(item => item.stage === stage) || [],
})).filter(group => group.items.length))
const basePath = computed(() => {const patientId=catalog.value?.patient_id||Number(route.params.patientId);return patientId&&examinationId.value?`/patients/${patientId}/examinations/${examinationId.value}`:'/patients'})
const showGrid = ref(true)
const colorMap = ref<ReadingColorMap>('grayscale')
const compareColorMap = ref<ReadingColorMap>('grayscale')
watch(compareSource, current => { compareColorMap.value = getSourceColorMap(current) }, { immediate: true })
const compactReading = window.matchMedia('(max-width: 1050px)')
const compactSources = window.matchMedia('(max-width: 720px)')
const leftOpen = ref(window.innerWidth > 720), rightOpen = ref(!compactReading.matches)
const pendingImport = ref<ExternalImportRow[]>([]), importWarnings = ref<string[]>([]), importing = ref(false), importError = ref('')
const imageTargets = computed(() => [...(catalog.value?.sources || []), ...pendingImport.value.filter(row => row.selected && row.role === 'image').map(row => row.source)])
const viewStates = new Map<string, { slice: number; frame: number; center: number; width: number }>()
// A mask revision keeps the same image voxels. Retain its existing URL/cache identity.
const savedDrafts = new Map<string, Map<string, ReturnType<ReturnType<typeof getMaskDraft>['history']['snapshot']>>>()
const localMaskBaselines = new Map<string, ReturnType<typeof snapshotExternalMaskEdits>>()
const savedSourceIds = new Map<string, string>()
const revisionImages = new Map<string, { image: ReadingImage; kind: string }>()
const unexported = localSession.unexported
let lastReadySource = ''
const tool = ref<'navigate' | 'pan' | 'zoom' | 'window' | 'brush' | 'erase' | 'mask-move'>('navigate')
const brushMode = ref<'brush' | 'erase'>('brush')
const brushActive = computed(() => tool.value === 'brush' || tool.value === 'erase')
watch(tool, value => { if (value === 'brush' || value === 'erase') brushMode.value = value })
const tools = [ { id: 'navigate', label: '浏览' }, { id: 'pan', label: '画布平移' } ] as const
const moving = computed(()=>source.value?maskFileState(source.value.id).busy.value:false)
const moveAxes = [{ index: 0, label: 'X' }, { index: 1, label: 'Y' }, { index: 2, label: 'Z' }] as const
const numericMoveEnabled = ref(false)
const moveTarget = ref('')
const numericMove = shallowRef<{ sourceId: string; anchor: Vec3; dimensions: Vec3; preview: MaskMovePreview & { origin: 'numeric' } } | null>(null)
const moveOffset = computed<Vec3>(() => numericMove.value?.preview.delta ?? [0, 0, 0])
const moveDimensions = computed<Vec3>(() => numericMove.value?.dimensions ?? moveAxes.map(({ index }) => source.value?.image.shape[index] ?? 0) as Vec3)
const saveProgress = ref('')
let workspaceSaveController:AbortController|undefined
const zone = ref<1 | 2 | 3>(2), brushSize = ref(5), opacity = ref(.35)
const selectedMaskId = ref(''), visibleMaskIds = ref<string[]>([]), maskColors = ref<Record<string, string>>({})
const visibleZones = computed(() => (source.value?.masks ?? []).filter(mask => visibleMaskIds.value.includes(mask.id || mask.zone)).map(mask => mask.zone))
const chosenMaskIds = new Map<string, string[]>()
function rememberVisibleMasks() {
  if (source.value && !external.value) chosenMaskIds.set(source.value.id, [...visibleMaskIds.value])
}
const compareVisibleMaskIds = computed(() => {
  const peer = compareSource.value
  if (!peer) return []
  const primaryZones = new Set(source.value?.masks.map(mask => mask.zone))
  if (peer.masks.some(mask => primaryZones.has(mask.zone)))
    return peer.masks.filter(mask => visibleZones.value.includes(mask.zone)).map(mask => mask.id || mask.zone)
  const stored = localSession.displayStates[peer.id] as { visibleMaskIds?: string[] } | undefined
  return chosenMaskIds.get(peer.id) ?? stored?.visibleMaskIds ?? [initialMaskId(peer)].filter(Boolean)
})
const compareVisibleZones = computed(() => (compareSource.value?.masks ?? []).filter(mask => compareVisibleMaskIds.value.includes(mask.id || mask.zone)).map(mask => mask.zone))
function moveGroupName(item: ReadingSource) {
  const labels: Record<string, string> = { wg: '全腺', tz: 'TZ', pz: 'PZ' }
  const zones = item.masks.map(mask => labels[mask.zone] ?? mask.label)
  return `${item.kind === 't2w' ? 'MRI' : modalityLabels[item.kind]} 掩膜（${zones.join('/')}）`
}
const moveSelection = computed(() => source.value?.id === moveTarget.value
  ? source.value.masks.map(mask => mask.id || mask.zone) : [])
const maskItems = computed(() => (source.value?.masks || []).map((mask, index) => ({ id: mask.id || mask.zone, name: mask.label || mask.name, color: maskColors.value[mask.id || mask.zone] || mask.color || ['#42c9a0', '#59a9ff', '#f5bb58', '#b48aff', '#f377ab', '#55d5d1'][index % 6] })))
const zones = [ { key: 'wg', label: 1, name: '完整前列腺', color: '#42c9a0' }, { key: 'pz', label: 2, name: '外周带', color: '#59a9ff' }, { key: 'tz', label: 3, name: '移行带 / 内腺', color: '#f5bb58' } ]
const eraseTarget = computed(() => tool.value === 'erase' ? maskItems.value.find(item => item.id === selectedMaskId.value) : undefined)
watch(source, current => {
  colorMap.value = getSourceColorMap(current)
  const ids = current?.masks.map(mask => mask.id || mask.zone) || []
  if (external.value && current && !localMaskBaselines.has(current.id))
    localMaskBaselines.set(current.id, snapshotExternalMaskEdits(current, ids))
  const preferred=current?localSession.displayStates[current.id] as Record<string,unknown>|undefined:undefined
  const initial = initialMaskId(current)
  if (!ids.includes(selectedMaskId.value)) selectedMaskId.value = initial
  if(typeof preferred?.selectedMaskId==='string'&&ids.includes(preferred.selectedMaskId))selectedMaskId.value=preferred.selectedMaskId
  const remembered = current && (external.value ? preferred?.visibleMaskIds : chosenMaskIds.get(current.id))
  visibleMaskIds.value = Array.isArray(remembered) ? ids.filter(id => remembered.includes(id)) : initial ? [initial] : []
  if(typeof preferred?.opacity==='number')opacity.value=Math.max(0,Math.min(1,preferred.opacity))
  if(preferred?.maskColors&&typeof preferred.maskColors==='object')for(const [id,color]of Object.entries(preferred.maskColors))if(typeof color==='string'&&/^#[a-f0-9]{6}$/i.test(color))maskColors.value[id]=color
  current?.masks.forEach((mask, index) => {
    const id = mask.id || mask.zone
    if (!maskColors.value[id]) maskColors.value[id] = mask.color || ['#42c9a0', '#59a9ff', '#f5bb58', '#b48aff', '#f377ab', '#55d5d1'][index % 6]!
  })
  if (current?.masks.length && !current.masks.some(mask => mask.zone === zones.find(item => item.label === zone.value)?.key)) {
    zone.value = zones.find(item => item.key === current.masks[0]!.zone)?.label as 1 | 2 | 3 || 1
  }
}, { immediate: true })
watch(()=>[selectedMaskId.value,visibleMaskIds.value,maskColors.value,opacity.value],()=>{if(external.value&&source.value)localSession.displayStates[source.value.id]={selectedMaskId:selectedMaskId.value,visibleMaskIds:[...visibleMaskIds.value],maskColors:{...maskColors.value},opacity:opacity.value}},{deep:true})
watch(selectedMaskId, id => { const legacy = zones.find(item => item.key === id); if (legacy) zone.value = legacy.label as 1 | 2 | 3 })
const dirty = ref(false), imageReady = ref(false), imageLoading = ref(false), imageError = ref('')
const preview = shallowRef<{ originalDimensions: number[]; displayDimensions: number[]; strides: number[]; reason: string }>()
const editingAvailable = ref(false)
const slice = ref(1), frames = ref(1), frame = ref(1), windowCenter = ref(0), windowWidth = ref(1)
const compareFrame = ref<number>(), compareLoading = ref(false)
const compareWindowWidth = ref(1), compareWindowCenter = ref(0)
const selectedPane = ref<'primary' | 'compare'>('primary')
const comparisonSelected = computed(() => layout.value === 'compare' && selectedPane.value === 'compare' && !!compareSource.value)
const displayViewport = computed(() => comparisonSelected.value ? compareViewport.value : viewport.value)
const displayReady = computed(() => comparisonSelected.value ? compareFrame.value !== undefined && !compareLoading.value : imageReady.value && !imageLoading.value)
const displayWidth = computed(() => comparisonSelected.value ? compareWindowWidth.value : windowWidth.value)
const displayCenter = computed(() => comparisonSelected.value ? compareWindowCenter.value : windowCenter.value)
const displayColorMap = computed({ get: () => comparisonSelected.value ? compareColorMap.value : colorMap.value,
  set: value => {
    const current = comparisonSelected.value ? compareSource.value : source.value
    if (current) setSourceColorMap(current.id, value)
    const palette = comparisonSelected.value ? compareColorMap : colorMap
    palette.value = value
  } })

watch([() => compareSource.value?.id, () => layout.value === 'compare'], () => { compareFrame.value = undefined }, { flush: 'sync' })
type ComparisonPane = 'primary' | 'compare'
const linkViews = ref(true)
const outsidePane = ref<ComparisonPane | null>(null)
const comparisonGeometry = shallowRef<{ primary: ExternalGeometry; compare: ExternalGeometry } | null>(null)
const comparisonLinked = computed(() => !!comparisonGeometry.value && linkViews.value)
const pairReady = computed(() => !!comparisonGeometry.value && imageReady.value && compareFrame.value !== undefined)
let linkAnchor: ComparisonPane = 'primary'
let linking = false

watch([source, compareSource, () => layout.value === 'compare'], async ([first, second, comparing], _, onCleanup) => {
  comparisonGeometry.value = null
  outsidePane.value = null
  linkAnchor = 'primary'
  if (!comparing || !first || !second || !canLinkSources(first, second)) return
  let current = true
  onCleanup(() => { current = false })
  try {
    const [a, b] = await Promise.all([sourceGeometry(first), sourceGeometry(second)])
    const primary = referenceGeometry(a, first), compare = referenceGeometry(b, second)
    if (current) comparisonGeometry.value = { primary, compare }
  } catch {
    // A malformed registration can still be read independently in its native grid.
  }
}, { immediate: true, flush: 'sync' })

function syncComparison(from: ComparisonPane) {
  const pair = comparisonGeometry.value, first = source.value, second = compareSource.value
  if (!pair || !first || !second || !pairReady.value || !comparisonLinked.value) return
  const to = from === 'primary' ? 'compare' : 'primary'
  const origin = from === 'primary' ? first : second, target = to === 'primary' ? first : second
  const point = getReadingCrosshair(origin.id).value
  if (!point) return
  // The shared point is 3D. Each viewport chooses its own slice axis and orientation.
  const mapped = worldToVoxel(voxelToWorld(point, pair[from]), pair[to])
  if (mapped.some((value, axis) => !Number.isFinite(value) || Math.round(value) < 0 || Math.round(value) >= pair[to].dimensions[axis])) {
    outsidePane.value = to
    return
  }
  outsidePane.value = null
  linking = true
  try { setReadingCrosshair(target.id, mapped) }
  finally { linking = false }
}
function comparisonPositionChanged(from: ComparisonPane) {
  if (linking || !pairReady.value) return
  linkAnchor = from
  syncComparison(from)
}
watch(() => source.value && getReadingCrosshair(source.value.id).value, () => comparisonPositionChanged('primary'), { flush: 'sync' })
watch(() => compareSource.value && getReadingCrosshair(compareSource.value.id).value, () => comparisonPositionChanged('compare'), { flush: 'sync' })
watch([pairReady, linkViews], ([ready, enabled]) => {
  outsidePane.value = null
  if (ready && enabled) syncComparison(linkAnchor)
}, { flush: 'sync' })

const prostateRangeRequests = new Map<string, Promise<ProstateSliceRange | null>>()
const savedRange = useProstateRange(() => source.value, () => imageReady.value, prostateRangeRequests)
const compareSavedRange = useProstateRange(() => layout.value === 'compare' ? compareSource.value : null,
  () => compareFrame.value !== undefined, prostateRangeRequests)
const showDisplayRangePanel = false
const rangeEnds = [{ key: 'start', label: '开始层' }, { key: 'end', label: '结束层' }] as const
type RangeEnd = typeof rangeEnds[number]['key']
const displayExtensions = ref(new Map<string, Partial<Record<RangeEnd, number>>>())

function sourceDisplayRange(item: ReadingSource | null, saved: ProstateSliceRange | null) {
  const coverage = workingProstateRange(item, saved)
  const geometry = item?.image.geometry, order = headToFootAxis(geometry)
  const automatic = glandSliceLimits(coverage, geometry)
  const key = JSON.stringify([item?.examination_id, item?.id, geometry?.grid_id])
  const extra = displayExtensions.value.get(key)
  let extent = coverage, limits = automatic
  if (extra && automatic && coverage && order) {
    limits = { start: Math.min(automatic.start, extra.start ?? automatic.start),
      end: Math.max(automatic.end, extra.end ?? automatic.end) }
    extent = { ...coverage, range: order.reverse
      ? { start: order.count - limits.end, end: order.count - limits.start }
      : { start: limits.start - 1, end: limits.end - 1 } }
  }
  const caption = prostateRangeCaption(extent, geometry)
  const expanded = limits?.start !== automatic?.start || limits?.end !== automatic?.end
  if (expanded && caption) {
    caption.label = caption.label.replace('前列腺范围', '显示范围')
    caption.title = `${caption.label}（从头到脚）`
  }
  return { item, key, automatic, limits, extent, order, caption, manual: !!extra,
    label: item?.kind === 't2w' ? 'MRI' : modalityLabels[item?.kind ?? 'other'] }
}

const primaryRange = computed(() => sourceDisplayRange(source.value, savedRange.value))
const secondaryRange = computed(() => sourceDisplayRange(compareSource.value, compareSavedRange.value))
const activeRange = computed(() => comparisonSelected.value ? secondaryRange.value : primaryRange.value)

const limitInputDraft = ref<{ key: string; edge: RangeEnd; text: string } | null>(null)
function displayLimitText(edge: RangeEnd) {
  const draft = limitInputDraft.value
  return draft?.key === activeRange.value.key && draft.edge === edge ? draft.text : activeRange.value.limits?.[edge] ?? ''
}
function changeDisplayLimit(edge: RangeEnd, event: Event) {
  const input = event.target as HTMLInputElement, layer = input.valueAsNumber
  const { key, automatic, limits, order } = activeRange.value
  const draft = limitInputDraft.value
  limitInputDraft.value = null
  if (!draft || draft.key !== key || draft.edge !== edge) return
  input.value = limits?.[edge].toString() ?? ''
  if (!automatic || !order || !Number.isInteger(layer) || layer < 1 || layer > order.count) return
  const extension = { ...displayExtensions.value.get(key) }
  if (edge === 'start' ? layer < automatic.start : layer > automatic.end) extension[edge] = layer
  else delete extension[edge]
  if (extension.start === undefined && extension.end === undefined) displayExtensions.value.delete(key)
  else displayExtensions.value.set(key, extension)
}

const staleSource = computed(() => sourceIsStale(source.value))
watch(staleSource, value => { if (value) tool.value = 'navigate' })
const canEditSource = computed(() => entryMode.value !== 'history' && !staleSource.value && (external.value || !recordReadonly.value) && !!source.value?.editable && !saving.value && !moving.value)
const canEdit = computed(() => canEditSource.value && editingAvailable.value && imageReady.value && !preview.value && !imageLoading.value)
const canAdjustMove = computed(() => numericMoveEnabled.value && !loading.value && !!moveSelection.value.length && (numericMove.value ? canEditSource.value : canEdit.value))
const remapping = ref(false)
const showMriRemap = computed(() => entryMode.value !== 'history' && source.value?.kind === 't2w' && !!source.value.can_remap_mri)
const canRemap = computed(() => showMriRemap.value && !recordReadonly.value && !staleSource.value && !loading.value
  && !saving.value && !moving.value && !numericMove.value && !error.value && (!dirty.value || canEdit.value))
let catalogVersion = 0
let updatingSavedScope = false

function reportError(cause: unknown) { ElMessage.error(cause instanceof Error ? cause.message : '操作失败，请重试') }

function previewMovePosition(draft: NonNullable<typeof numericMove.value>) {
  const position = moveAxes.map(({ index }) => Math.max(0, Math.min(draft.dimensions[index] - 1,
    draft.anchor[index] + draft.preview.delta[index]))) as Vec3
  setReadingCrosshair(draft.sourceId, position)
}

function clearNumericMove(restorePosition = true) {
  const draft = numericMove.value
  if (!draft) return
  numericMove.value = null
  const state = maskFileState(draft.sourceId)
  if (state.preview.value === draft.preview) state.preview.value = null
  if (restorePosition) setReadingCrosshair(draft.sourceId, draft.anchor)
}

function setNumericMoveEnabled(enabled: boolean) {
  numericMoveEnabled.value = enabled
  if (!enabled) {
    clearNumericMove()
    moveTarget.value = ''
  }
}

async function chooseMoveGroup(id: string) {
  clearNumericMove()
  if (!id) { moveTarget.value = ''; return false }
  if (source.value?.id !== id) await selectSource(id)
  if (source.value?.id !== id) return false
  setNumericMoveEnabled(true)
  moveTarget.value = id
  tool.value = 'navigate'
  return true
}

function publishNumericMove(delta: Vec3) {
  const current = source.value
  if (!current || !canAdjustMove.value) return
  if (numericMove.value && numericMove.value.sourceId !== current.id) { setNumericMoveEnabled(false); return }
  if (delta.every((value, axis) => value === moveOffset.value[axis])) return
  if (!delta.some(Boolean)) { clearNumericMove(); return }
  const dimensions = moveDimensions.value
  if (dimensions.some(size => !Number.isSafeInteger(size) || size < 1)) return
  const state = maskFileState(current.id)
  if (state.preview.value && state.preview.value !== numericMove.value?.preview) return
  try {
    const anchor = numericMove.value?.anchor ?? viewport.value?.getCrosshair() ?? getReadingCrosshair(current.id).value
      ?? dimensions.map(size => Math.floor(size / 2)) as Vec3
    const preview: MaskMovePreview & { origin: 'numeric' } = { ids: movingMaskIds(current, moveSelection.value), delta,
      axis: current.image.geometry?.anatomical_axes?.axial.axis ?? 2, origin: 'numeric' }
    tool.value = 'navigate'
    const draft = { sourceId: current.id, anchor: [...anchor] as Vec3, dimensions, preview }
    numericMove.value = draft
    state.preview.value = preview
    previewMovePosition(draft)
  } catch (cause) { reportError(cause) }
}

function setMoveOffset(axis: 0 | 1 | 2, value: number) {
  if (!canAdjustMove.value || !Number.isSafeInteger(value)) return
  const limit = moveDimensions.value[axis], delta: Vec3 = [...moveOffset.value]
  delta[axis] = Math.max(-limit, Math.min(limit, value))
  if (delta[axis] === moveOffset.value[axis]) return
  publishNumericMove(delta)
}

function inputMoveOffset(axis: 0 | 1 | 2, event: Event) {
  const input = event.target as HTMLInputElement
  if (!input.validity.badInput) setMoveOffset(axis, input.value === '' ? 0 : input.valueAsNumber)
}

async function applyNumericMove() {
  const draft = numericMove.value, current = source.value
  if (!draft || !current || draft.sourceId !== current.id || !canAdjustMove.value) return
  let applied = false
  try {
    const coverage = workingProstateRange(current, savedRange.value, false)
    const result = await translateMask(current, draft.preview.ids, draft.preview.delta, undefined, coverage ?? undefined)
    applied = true
    if (source.value?.id === current.id) {
      dirty.value = sourceMaskDirty(current.id)
      previewMovePosition(draft)
    }
    if (result.clippedVoxels) ElMessage.warning(`已平移掩膜，${result.clippedVoxels} 个体素移出图像边界，可撤销恢复`)
  } catch (cause) { reportError(cause) }
  finally { if (numericMove.value === draft) clearNumericMove(!applied) }
}

watch(() => source.value?.id, () => { selectedPane.value = 'primary'; setNumericMoveEnabled(false) }, { flush: 'sync' })
watch(tool, value => { if (value !== 'navigate') setNumericMoveEnabled(false) }, { flush: 'sync' })
watch(() => route.fullPath, () => clearNumericMove(), { flush: 'sync' })
function openWorkspace(path: string) {
  void router.push(path).catch(() => ElMessage.error('页面切换失败，请重试'))
}

function togglePanel(side: 'left' | 'right') {
  const target = side === 'left' ? leftOpen : rightOpen
  target.value = !target.value
  if (target.value && window.innerWidth <= 720) (side === 'left' ? rightOpen : leftOpen).value = false
}
function compactChanged() { if (compactReading.matches) rightOpen.value = false; if (window.innerWidth <= 720) leftOpen.value = false }
function backFromReading() { void router.push(returnTarget.value) }
function entryChanged(event: Event) {
  const value = (event as CustomEvent<{ returnTo?: string }>).detail?.returnTo
  if (typeof value === 'string' && /^\/(?!\/)/.test(value)) entryReturnTo.value = value
}
function catalogScope() {
  const parseIds = (value: unknown, name: string) => {
    if (value === undefined) return undefined
    const values = String(value).split(',')
    if (!values.length || values.some(value => !/^\d+$/.test(value) || !Number.isSafeInteger(Number(value)) || Number(value) <= 0)) throw new Error(`${name}参数无效，请从检查页面重新打开阅片`)
    return [...new Set(values.map(Number))]
  }
  const series = parseIds(route.query.seriesIds, '序列')
  const compatible = !series && /^series-(\d+)$/.exec(String(route.query.source || ''))
  const jobs = parseIds(route.query.jobId, '结果任务')
  if (jobs && jobs.length !== 1) throw new Error('一次只能核查一个分析任务')
  let kinds: string[] | undefined
  if (route.query.kinds !== undefined) {
    kinds = [...new Set(String(route.query.kinds).split(','))]
    if (!kinds.length || kinds.some(kind => !['t2w', 'dwi', 'adc', 'ct', 'pet', 'other'].includes(kind))) throw new Error('影像类型参数无效，请重新打开阅片')
  }
  return { job: jobs?.[0], series: series || (compatible ? [Number(compatible[1])] : undefined), kinds }
}
function restoreMaskEdits(current: ReadingSource) {
  clearNumericMove()
  discardMaskFiles(current.id)
  if (external.value) {
    const baseline = localMaskBaselines.get(current.id)
    if (baseline) restoreExternalMaskEdits(current, baseline)
  }
  const saved = savedDrafts.get(current.id)
  const ids = new Set([LEGACY_MASK_ID, ...current.masks.map(mask => mask.id || mask.zone)])
  for (const id of ids) {
    const draft = getMaskDraft(current.id, id)
    draft.history.restore(saved?.get(id) ?? { baseline: new Map(), values: new Map(), undo: [], redo: [] })
    draft.revision.value++
  }
  dirty.value = sourceMaskDirty(current.id)
}
async function allowDiscard(discardChanges = true) {
  // Session expiry must close the patient workspace immediately.
  if (!auth.user) return true
  if (saving.value || moving.value) { ElMessage.info('正在处理或保存掩膜，请稍候'); return false }
  if (!dirty.value && !(source.value && sourceMaskDirty(source.value.id))) return true
  if (external.value && source.value) {
    preserveLocalChanges()
    unexported.add(source.value.id); viewport.value?.markSaved(); dirty.value = false
    return true
  }
  try {
    await ElMessageBox.confirm('当前 mask 修改尚未保存，离开后将丢失这些修改。', '离开阅片', { type: 'warning', confirmButtonText: '放弃修改并离开', cancelButtonText: '继续编辑' })
    if (!discardChanges) return true
    if (source.value) restoreMaskEdits(source.value)
    return true
  } catch { return false }
}
async function allowLeave() {
  if (!auth.user) return true
  if (!external.value) return allowDiscard()
  if (saving.value || moving.value) {
    ElMessage.info('正在处理或保存掩膜，请稍候')
    return false
  }
  if (!dirty.value && !localSession.hasUnsavedChanges()) return true
  try {
    await ElMessageBox.confirm('本地 Mask 还有未保存的修改。请先保存，或确认工作区 ZIP 已下载完成后再退出。', '退出阅片', {
      type: 'warning', confirmButtonText: '仍然退出', cancelButtonText: '继续编辑',
    })
    return allowDiscard()
  } catch { return false }
}
// Logout clears drafts only after its request succeeds. Keep clinical edits if it fails.
defineExpose({ confirmExit: () => external.value ? allowLeave() : allowDiscard(false) })
function preserveLocalChanges() {
  const current = source.value
  if (!current || !external.value) return
  const perMask = viewport.value?.getMaskChanges?.() || {}
  if (Object.keys(perMask).length) for (const [id, changes] of Object.entries(perMask)) saveExternalMaskEdits(current, id, changes)
  else saveExternalEdits(current, viewport.value?.getChanges() || [])
}
function clearViewState() { clearNumericMove(); imageReady.value = false; editingAvailable.value = false; imageError.value = ''; preview.value = undefined; dirty.value = false; tool.value = 'navigate'; slice.value = 1; frames.value = 1; frame.value = 1 }
async function loadCatalog(preferred = selectedId.value, discard = false, retainView = false) {
  if (discard && !(await allowDiscard())) return
  const id = examinationId.value
  if (!id) return
  const version = ++catalogVersion
  loading.value = true; error.value = ''
  try {
    const scope = catalogScope(), requestedJob = scope.job
    if (!scope.job && !scope.series?.length) { remoteCatalog.value = undefined; seriesPicker.value = true; return }
    const value = await readingApi.catalog(id, scope.job, scope.series, scope.kinds)
    if (version !== catalogVersion) return
    value.sources=[...new Map([...additionalSources.value,...value.sources].map(item=>[item.id,item])).values()]
    for (const item of value.sources) {
      const reused = revisionImages.get(item.id)
      if (reused && reused.kind === item.kind && canReuseReadingImage(reused.image, item.image)) item.image = { ...reused.image, slice_provenance: item.image.slice_provenance }
      else if (reused) revisionImages.delete(item.id)
      const previous = remoteCatalog.value?.sources.find(source => source.id === item.id)
      if (previous && sourceRevision(previous) !== sourceRevision(item)) {
        savedDrafts.delete(item.id)
        if (!retainView || !canReuseReadingImage(previous.image, item.image)) {
          viewStates.delete(item.id)
          if (lastReadySource === item.id) lastReadySource = ''
        }
      }
    }
    remoteCatalog.value = value
    const candidate = value.sources.find(item => item.id === preferred)
      || value.sources.find(item => item.id === route.query.source)
      || value.sources.find(item => requestedJob && item.job_id === requestedJob)
      || value.sources.find(item => item.is_current && item.stage === 'segmentation')
      || value.sources[0]
    if (!retainView || selectedId.value !== candidate?.id) clearViewState()
    selectedId.value = candidate?.id || ''
    if (!value.sources.some(item => item.id === compareId.value && item.id !== selectedId.value)) compareId.value = value.sources.find(item => item.id !== selectedId.value)?.id || ''
    if (layout.value === 'compare' && !compareId.value) layout.value = 'axial'
  } catch (cause) { if (version === catalogVersion) error.value = (cause as Error).message }
  finally { if (version === catalogVersion) loading.value = false }
}
async function selectSource(id: string) {
  if (id === selectedId.value || !(await allowDiscard())) return
  if (source.value && imageReady.value) viewStates.set(source.value.id, { slice: slice.value, frame: frame.value, center: windowCenter.value, width: windowWidth.value })
  const previous=selectedId.value
  clearViewState(); selectedId.value = id
  if(compareId.value===id)compareId.value=previous||catalog.value?.sources.find(item=>item.id!==id)?.id||''
  if (external.value) localSession.selectedId = id
}
function ready(data: { slices: number; index: number; min: number; max: number; volumeCount: number; windowCenter?: number; windowWidth?: number; frameIndex?: number; editableAvailable?: boolean; mode?: 'volume' | 'slice'; preview?: { originalDimensions: number[]; displayDimensions: number[]; strides: number[]; reason: string } }) {
  slice.value = data.index + 1
  frames.value = Math.max(1, data.volumeCount); frame.value = (data.frameIndex ?? 0) + 1
  preview.value = data.preview
  editingAvailable.value = data.editableAvailable ?? false
  windowCenter.value = Math.round((data.windowCenter ?? (data.min + data.max) / 2) * 100) / 100
  windowWidth.value = Math.max(.01, Math.round((data.windowWidth ?? data.max - data.min) * 100) / 100)
  imageReady.value = true; imageError.value = ''
  if (source.value && lastReadySource !== source.value.id) {
    lastReadySource = source.value.id
    const remembered = viewStates.get(source.value.id)
    if (remembered) {
      viewport.value?.setWindow(remembered.center, remembered.width)
      if (remembered.frame !== frame.value) viewport.value?.setFrame(remembered.frame - 1)
      const axis=viewport.value?.getSliceAxis() ?? source.value.image.geometry?.anatomical_axes?.axial.axis ?? 2
      const rememberedIndex = viewport.value?.getCrosshair()?.[axis] ?? remembered.slice - 1
      if (rememberedIndex !== slice.value - 1) viewport.value?.setSlice(rememberedIndex)
    }
  }
}
type WindowField = 'width' | 'center'
const windowInputDraft = ref<{ field: WindowField; comparison: boolean; sourceId?: string; text: string } | null>(null)
function stageWindowInput(field: WindowField, event: Event) {
  const comparison = comparisonSelected.value
  const item = comparison ? compareSource.value : source.value
  windowInputDraft.value = { field, comparison, sourceId: item?.id, text: (event.target as HTMLInputElement).value }
}
function windowInputText(field: WindowField) {
  const draft = windowInputDraft.value
  if (draft?.field === field && draft.comparison === comparisonSelected.value) return draft.text
  return field === 'width' ? displayWidth.value : displayCenter.value
}
function editWindowValue(field: WindowField, event: Event) {
  const draft = windowInputDraft.value
  if (!draft || draft.field !== field) return
  const input = event.target as HTMLInputElement, value = input.valueAsNumber
  windowInputDraft.value = null
  const item = draft.comparison ? compareSource.value : source.value
  if (!item || item.id !== draft.sourceId) return
  const center = draft.comparison ? compareWindowCenter : windowCenter
  const width = draft.comparison ? compareWindowWidth : windowWidth
  const target = draft.comparison ? compareViewport.value : viewport.value
  if (Number.isFinite(value) && (field === 'center' || value >= .01)) {
    if (field === 'width') width.value = value
    else center.value = value
    target?.setWindow(center.value, width.value)
  }
  input.value = String(field === 'width' ? width.value : center.value)
}
function compareDisplayChanged(data: { windowCenter: number; windowWidth: number }) {
  compareWindowCenter.value = Math.round(data.windowCenter * 100) / 100
  compareWindowWidth.value = Math.max(.01, Math.round(data.windowWidth * 100) / 100)
}
function displayChanged(data: { windowCenter: number; windowWidth: number }) { windowCenter.value = Math.round(data.windowCenter * 100) / 100; windowWidth.value = Math.round(data.windowWidth * 100) / 100 }
function positionChanged(index: number) { if (imageReady.value && !imageLoading.value) slice.value = index + 1 }
function onImageError(message: string) { imageError.value = message; imageReady.value = false }
function workspaceDisplayStates(){
  return Object.fromEntries(localSession.sources.map(item=>[item.id,{...(localSession.displayStates[item.id] as Record<string,unknown>??{}),...readingViewSnapshot(item.id),colorMap:getSourceColorMap(item),...(item.id===source.value?.id?{selectedMaskId:selectedMaskId.value,visibleMaskIds:[...visibleMaskIds.value],maskColors:{...maskColors.value},opacity:opacity.value}:{} )}]))
}
function restoreWorkspaceDisplay(states:Record<string,unknown>){
  for(const [id,state]of Object.entries(states)){
    localSession.displayStates[id]=state
    restoreReadingViewSnapshot(id,state)
    if(state&&typeof state==='object'&&'colorMap'in state&&['pet-hot','grayscale'].includes(String(state.colorMap)))setSourceColorMap(id,state.colorMap as ReadingColorMap)
  }
}
async function saveWorkspace(){
  if (numericMove.value) { ElMessage.info('请先应用或取消掩膜平移预览'); return }
  if(!external.value||!localSession.sources.length||saving.value||moving.value)return
  preserveLocalChanges()
  const items=[...localSession.sources]
  saving.value=true;saveProgress.value='正在保存工作区';workspaceSaveController=new AbortController()
  try{
    const result=await exportLocalWorkspace(items,workspaceDisplayStates(),{signal:workspaceSaveController.signal,onProgress:value=>saveProgress.value=value.message})
    if(result.saved)ElMessage.success('已导出影像、Mask 和工作区设置；源文件请使用“保存修改”写回')
    else ElMessage.info('已发起完整工作区下载，请在浏览器中确认下载完成')
  }catch(cause){if(!(cause instanceof DOMException&&cause.name==='AbortError'))reportError(cause)}
  finally{saving.value=false;saveProgress.value='';workspaceSaveController=undefined}
}
async function saveLocalChanges(){
  if(!external.value||saving.value||moving.value)return
  if(!canWriteLocalMaskFiles){await saveWorkspace();return}
  preserveLocalChanges()
  const items=localSession.sources.filter(item=>item.masks.length&&(sourceMaskDirty(item.id)||unexported.has(item.id)))
  if(!items.length){ElMessage.info('没有需要保存的 Mask 修改');return}
  saving.value=true;saveProgress.value='正在准备写回 Mask 源文件…';workspaceSaveController=new AbortController()
  try{
    const result=await saveLocalSourceMasks(items,{signal:workspaceSaveController.signal,imageFiles:localSession.sources.flatMap(item=>item.image.dicomFiles||(item.image.file?[item.image.file]:[])),onProgress:message=>saveProgress.value=message,onSourceSaved:id=>{ unexported.delete(id); localMaskBaselines.delete(id) }})
    ElMessage.success(`已将 ${result.count} 个 Mask 写回本地文件`)
  }catch(cause){if(cause instanceof MaskSaveNeedsGesture)ElMessage.info(cause.message);else if(!(cause instanceof DOMException&&cause.name==='AbortError'))reportError(cause)}
  finally{dirty.value=source.value?sourceMaskDirty(source.value.id):false;saving.value=false;saveProgress.value='';workspaceSaveController=undefined}
}
async function save() {
  if (numericMove.value) { ElMessage.info('请先应用或取消掩膜平移预览'); return }
  if(external.value){await saveLocalChanges();return}
  const current = source.value
  if (!current || !canEdit.value || !dirty.value) return
  saving.value = true
  let temporaryFiles: File[] = []
  try {
    const examId = current.examination_id || examinationId.value
    const persistedSource = persistedReadingSource(current, savedSourceIds)
    const patch = sourceMaskPatch(current, remoteCatalog.value?.mask_patch_limit)
    let saved: MaskSaveResult
    if (patch) {
      saveProgress.value = '正在保存 Mask 修改…'
      saved = await readingApi.savePatch(examId, persistedSource, patch)
    } else {
      saveProgress.value = '正在生成修改后的 Mask…'
      const files = await editedPatientMaskFiles(current)
      temporaryFiles = files.map(item => item.file)
      saveProgress.value = '正在保存 Mask…'
      const coverage = workingProstateRange(current, savedRange.value, false)
      saved = await readingApi.saveFiles(examId, persistedSource, files, coverage?.occupied_counts)
    }
    revisionImages.set(saved.source_id, { image: current.image, kind: current.kind })
    markSourceMasksSaved(current.id, undefined, true); dirty.value = false
    savedDrafts.set(current.id, new Map(current.masks.map(mask => { const id = mask.id || mask.zone; return [id, getMaskDraft(current.id, id).history.snapshot()] })))
    // Keep the renderer and cumulative edits; advance only the persisted lineage.
    applySavedSourceLineage(catalog.value?.sources || [], current.job_id, saved, savedSourceIds)
    if(route.query.jobId){updatingSavedScope=true;try{await router.replace({query:{...route.query,jobId:String(saved.job_id),source:current.id}})}finally{updatingSavedScope=false}}
    const validationIssue = saved.validation_issues?.flatMap(item => item.issues).find(Boolean)
    if (validationIssue) ElMessage.info(`修改已保存。${validationIssue}`)
    else ElMessage.success('修改已保存，阅片位置已保留。')
  } catch (cause) { reportError(cause) }
  finally { releaseMaskWorkFiles(temporaryFiles); saving.value = false; saveProgress.value = '' }
}
async function remapMri() {
  const current = source.value
  if (!canRemap.value || !current?.job_id) return
  if (dirty.value || sourceMaskDirty(current.id)) {
    dirty.value = true
    await save()
    if (dirty.value || sourceMaskDirty(current.id) || source.value?.id !== current.id) return
  }
  saving.value = true
  remapping.value = true
  saveProgress.value = '正在重新映射 MRI 掩膜…'
  try {
    const saved = await readingApi.remapMri(current.examination_id || examinationId.value, current.job_id, current.mask_revision ?? '')
    await loadCatalog(current.id, false, true)
    const modalities = saved.mapped_modalities.map(kind => modalityLabels[kind]).join('、')
    const skipped = saved.skipped_modalities?.map(item => `${modalityLabels[item.kind] ?? item.kind}：${item.reason}`) ?? []
    const issue = saved.validation_issues?.flatMap(item => item.issues).find(Boolean)
    const notices = [...skipped, ...(issue ? [issue] : []), ...(error.value ? ['结果列表未能刷新，请重新打开阅片页'] : [])]
    if (notices.length) ElMessage.warning(`已更新 ${modalities} 掩膜。${notices.join('。')}`)
    else ElMessage.success(`已重新映射到 ${modalities}`)
  } catch (cause) { reportError(cause) }
  finally { remapping.value = false; saving.value = false; saveProgress.value = '' }
}
function unload(event: BeforeUnloadEvent) { if (auth.user && (dirty.value || (source.value && sourceMaskDirty(source.value.id)) || saving.value || moving.value || localSession.hasUnsavedChanges())) { event.preventDefault(); event.returnValue = '' } }
function keyboard(event: KeyboardEvent) {
  // Save remains available while a Mask name, brush size or other input has focus.
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    event.preventDefault()
    if (!event.repeat && !pendingImport.value.length && (external.value || dirty.value || numericMove.value)) void save()
    return
  }
  if (event.key === 'Escape' && numericMove.value && !moving.value) {
    event.preventDefault()
    clearNumericMove()
    return
  }
  if (event.target instanceof HTMLElement && (event.target.closest('input,textarea,select,[contenteditable="true"],.el-select') || pendingImport.value.length)) return
  if (event.ctrlKey || event.metaKey) {
    if (event.key.toLowerCase() === 'z' && canEdit.value && !numericMove.value) { event.preventDefault(); if (event.shiftKey) viewport.value?.redo(); else viewport.value?.undo() }
    return
  }
  if (!imageReady.value) return
  const keys = { v: 'navigate', b: 'brush', e: 'erase', t: 'pan', w: 'window',m:'mask-move' } as const
  const chosen = keys[event.key.toLowerCase() as keyof typeof keys]
  if (chosen && (!['brush', 'erase','mask-move'].includes(chosen) || canEdit.value)) { tool.value = chosen; event.preventDefault() }
  if (event.key.toLowerCase() === 'g') { showGrid.value = !showGrid.value; event.preventDefault() }
  if (event.key === 'Escape') tool.value = 'navigate'
  if (event.key === 'ArrowUp' || event.key === 'ArrowDown') { event.preventDefault(); displayViewport.value?.scrollSlice(event.key === 'ArrowUp' ? 1 : -1) }
}
onBeforeRouteLeave(allowLeave)
onBeforeRouteUpdate(async to => {
  if (updatingSavedScope || to.fullPath === route.fullPath) return true
  const nextExamination = Number(to.params.examinationId || to.query.examinationId || 0)
  return nextExamination === examinationId.value && to.path === route.path ? allowDiscard() : allowLeave()
})
watch(examinationId, () => { additionalSources.value=[]; remoteCatalog.value = undefined; selectedId.value = external.value ? localSession.selectedId : ''; clearViewState(); void loadCatalog() })
watch(() => [route.query.source, route.query.jobId, route.query.seriesIds, route.query.kinds], () => { if (examinationId.value && !updatingSavedScope) void loadCatalog('') })

const casePicker = ref(false), fileInput = ref<HTMLInputElement>(), folderInput = ref<HTMLInputElement>()
const scanning = ref(false), scanMessage = ref(''), scanCompleted = ref(0), scanTotal = ref(0), draggingFiles = ref(false)
let scanController: AbortController | undefined
watch(() => auth.user?.id, value => { if (!value){ scanController?.abort();workspaceSaveController?.abort() } })
async function openLocalFiles(asMasks=false){
  if(scanning.value||pendingImport.value.length)return
  try{
    const picked=pickLocalFiles()
    if(!picked){(asMasks?localMaskInput.value:fileInput.value)?.click();return}
    await openFiles(await picked,asMasks)
  }catch(cause){if(!(cause instanceof DOMException&&cause.name==='AbortError'))reportError(cause)}
}
async function openLocalFolder(){
  if(scanning.value||pendingImport.value.length)return
  try{
    const picked=pickLocalDirectory()
    if(!picked){folderInput.value?.click();return}
    await openFiles(await picked)
  }catch(cause){if(!(cause instanceof DOMException&&cause.name==='AbortError'))reportError(cause)}
}
async function openFiles(files: File[], asMasks = false) {
  draggingFiles.value = false
  if (!files.length || scanning.value || pendingImport.value.length || !external.value) return
  if (files.length > 10000) { ElMessage.warning('一次最多打开 10000 个文件，请分批添加'); return }
  scanning.value = true; error.value = ''; scanCompleted.value = 0; scanTotal.value = files.length; scanMessage.value = '正在识别影像…'
  scanController = new AbortController()
  const signal = scanController.signal
  try {
    const result = await prepareExternalImages(files, { signal, onProgress: value => {
      scanCompleted.value = value.completed; scanTotal.value = value.total; scanMessage.value = value.message
    } })
    if (signal.aborted) return
    if(result.workspace){restoreWorkspaceDisplay(result.workspace.displayStates);localSession.append(result.sources.map(item=>markRaw(item)),result.warnings);if(!selectedId.value){selectedId.value=result.sources[0]?.id||'';localSession.selectedId=selectedId.value}return}
    if (result.sources.length) { pendingImport.value = buildExternalImportPlan(result.sources, localSession.sources).map(row => ({ ...row, ...(asMasks ? { role: 'mask' as const, targetId: source.value?.id || '' } : {}), source: markRaw(row.source) })); importWarnings.value = result.warnings; importError.value = '' }
    else localSession.append([], result.warnings)
    if (!result.sources.length && !result.warnings.length) ElMessage.info('没有识别到可查看的影像')
  } catch (cause) { if (!signal.aborted) error.value = (cause as Error).message }
  finally { scanning.value = false; scanController = undefined }
}
async function cancelImport() {
  if (importing.value) return
  const items = pendingImport.value.map(row => row.source)
  pendingImport.value = []; importWarnings.value = []; importError.value = ''
  await disposeExternalImages(items)
}
async function confirmImport() {
  if (!pendingImport.value.length || importing.value) return
  if (!(await allowDiscard())) return
  importing.value = true; importError.value = ''
  try {
    const rows = pendingImport.value
    const merged = await applyExternalImportPlan(rows, localSession.sources)
    revealAddedLocalMasks(localSession.sources, merged, localSession.displayStates)
    localSession.setSources(merged)
    localSession.append([], importWarnings.value)
    const skipped = rows.filter(row => !row.selected).map(row => row.source)
    pendingImport.value = []; importWarnings.value = []
    if (skipped.length) void disposeExternalImages(skipped)
    if (!selectedId.value || !merged.some(item => item.id === selectedId.value)) { clearViewState(); selectedId.value = merged[0]?.id || ''; localSession.selectedId = selectedId.value }
    if (!compareId.value) compareId.value = merged.find(item => item.id !== selectedId.value)?.id || ''
  } catch (cause) { importError.value = (cause as Error).message }
  finally { importing.value = false }
}
async function createLocalMask() {
  const current = source.value
  if (!external.value || !current || creatingMask.value || !imageReady.value) return
  creatingMask.value = true
  try {
    const result = await ElMessageBox.prompt('为新的空白标注命名，随后可用画笔绘制。', '新建 Mask', { inputValue: `Mask ${current.masks.length + 1}`, inputPattern: /\S/, inputErrorMessage: '请输入名称' })
    const geometry = await externalGeometry(current)
    if (!geometry.verified) throw new Error('影像缺少明确的空间坐标，无法新建对齐的 Mask')
    const id = `local-mask-${randomId()}`, name = result.value.trim()
    const file = createEmptyMaskFile(geometry, name)
    const mask = { ...current.image, shape: current.image.shape.slice(0, 3), content_id: undefined, decoded_byte_size: file.size - 352, id, zone: id, label: name, name: file.name, file, url: '', dicomFiles: undefined, byte_size: file.size, volume_count: 1 }
    const merged = localSession.sources.map(item => item.id === current.id ? markRaw({ ...item, masks: [...item.masks, mask], editable: true }) : item)
    revealAddedLocalMasks(localSession.sources, merged, localSession.displayStates)
    localSession.setSources(merged)
    unexported.add(current.id)
    ElMessage.success('空白 Mask 已创建，可使用画笔绘制')
  } catch (cause) { if (cause !== 'cancel' && cause !== 'close') reportError(cause) }
  finally { creatingMask.value = false }
}
function selectedMaskFiles(event: Event) {
  const input = event.target as HTMLInputElement, files = Array.from(input.files || [])
  input.value = ''; void openFiles(files, true)
}

function selectedFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || []); input.value = ''; void openFiles(files)
}
function leftDropArea(event: DragEvent) {
  if (!(event.relatedTarget instanceof Node) || !(event.currentTarget as HTMLElement).contains(event.relatedTarget)) draggingFiles.value = false
}
async function dropped(event: DragEvent) {
  draggingFiles.value = false
  if (!external.value || scanning.value || !event.dataTransfer) return
  try{const picked=droppedLocalFiles(event.dataTransfer);if(picked){await openFiles(await picked);return}}
  catch(cause){reportError(cause);return}
  const entries = Array.from(event.dataTransfer.items).map(item => item.webkitGetAsEntry?.()).filter((item): item is FileSystemEntry => !!item)
  if (!entries.length) { await openFiles(Array.from(event.dataTransfer.files)); return }
  const files: File[] = []
  async function walk(entry: FileSystemEntry) {
    if (entry.isFile) {
      files.push(await new Promise<File>((resolve, reject) => (entry as FileSystemFileEntry).file(resolve, reject)))
      if (files.length > 10000) throw new Error('一次最多打开 10000 个文件，请分批添加')
    } else if (entry.isDirectory) {
      const reader = (entry as FileSystemDirectoryEntry).createReader()
      while (true) {
        const children = await new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject))
        if (!children.length) break
        for (const child of children) await walk(child)
      }
    }
  }
  try { for (const entry of entries) await walk(entry); await openFiles(files) }
  catch (cause) { reportError(cause) }
}
async function removeExternal(id: string) {
  if (id === selectedId.value && !(await allowDiscard())) return
  if (unexported.has(id)) {
    try { await ElMessageBox.confirm('这个影像的 Mask 修改尚未保存，关闭后会清除这些修改。', '关闭影像', { type: 'warning', confirmButtonText: '关闭并清除修改', cancelButtonText: '返回保存' }) }
    catch { return }
  }
  localSession.remove(id)
  unexported.delete(id); viewStates.delete(id)
  if (id === selectedId.value) { clearViewState(); selectedId.value = localSession.selectedId }
  if (id === compareId.value) compareId.value = localSession.sources.find(item => item.id !== selectedId.value)?.id || ''
}
async function clearExternal() {
  if (!(await allowDiscard())) return
  if (unexported.size) {
    try { await ElMessageBox.confirm('工作区中有尚未保存的 Mask 修改，关闭全部会清除这些修改。', '关闭全部影像', { type: 'warning', confirmButtonText: '关闭并清除修改', cancelButtonText: '返回保存' }) }
    catch { return }
  }
  scanController?.abort(); localSession.reset(); selectedId.value = ''; compareId.value = ''; clearViewState(); error.value = ''; unexported.clear(); viewStates.clear(); lastReadySource = ''
}
function changeLayout(value: 'axial' | 'mpr' | 'compare') {
  if (value === layout.value) return
  if(value==='compare'&&(catalog.value?.sources.length??0)<2){if(external.value)void openLocalFiles();else patientImagesDialog.value=true;return}
  layout.value = value
}
onMounted(() => { window.addEventListener('pds:reading-entry', entryChanged); window.addEventListener('beforeunload', unload); window.addEventListener('keydown', keyboard); compactReading.addEventListener('change', compactChanged); compactSources.addEventListener('change', compactChanged); void cleanupStaleNiftiFiles().catch(() => {});void cleanupStaleMaskWorkFiles();if (examinationId.value) void loadCatalog() })
onBeforeUnmount(() => { clearNumericMove(); workspaceSaveController?.abort();catalogVersion++; scanController?.abort(); if (pendingImport.value.length) void disposeExternalImages(pendingImport.value.map(row => row.source)); window.removeEventListener('pds:reading-entry', entryChanged); window.removeEventListener('beforeunload', unload); window.removeEventListener('keydown', keyboard); compactReading.removeEventListener('change', compactChanged); compactSources.removeEventListener('change', compactChanged) })
</script>

<template>
  <div class="reading-workspace" :class="{ 'dragging-files': draggingFiles, 'left-closed': !leftOpen, 'right-closed': !rightOpen }" @dragover.prevent="external && (draggingFiles = true)" @dragleave="leftDropArea" @drop.prevent="dropped">
    <input ref="fileInput" class="file-input" type="file" multiple @change="selectedFiles" />
    <input ref="folderInput" class="file-input" type="file" multiple webkitdirectory @change="selectedFiles" />
    <ReadingCasePicker v-model="casePicker" />
    <input v-if="external" ref="localMaskInput" type="file" class="file-input" multiple accept=".nii,.nii.gz,.zip" @change="selectedMaskFiles" />
    <ReadingPatientImagesDialog v-if="catalog && !external" v-model="patientImagesDialog" :patient-id="catalog.patient_id" :examination-id="examinationId" :existing-ids="catalog.sources.map(item=>item.id)" @added="addPatientSources" />
    <ReadingSeriesPicker v-model="seriesPicker" :examination-id="examinationId" @selected="chooseSeries" />
    <header class="workspace-topbar">
      <div class="workspace-brand"><div><strong>阅片工作台</strong><small>{{ external ? '本地影像与掩膜编辑' : `${catalog?.patient_name || '患者检查'} · ${catalog?.exam_number || ''}` }}</small></div></div>
      <div class="workspace-file-actions"><template v-if="external"><ElButton size="small" :loading="scanning" @click="openLocalFiles()">添加影像</ElButton><ElButton size="small" :disabled="scanning" @click="openLocalFolder">打开文件夹</ElButton><ElButton size="small" :disabled="!source || scanning" @click="openLocalFiles(true)">添加 Mask</ElButton></template><ElButton v-else-if="!resultReview" size="small" :disabled="saving || moving" @click="patientImagesDialog = true">添加影像</ElButton></div>
      <div class="workspace-exit"><ElButton class="panel-toggle" size="small" @click="togglePanel('left')">{{ leftOpen ? '收起影像' : '影像列表' }}</ElButton><ElButton class="panel-toggle" size="small" @click="togglePanel('right')">{{ rightOpen ? '收起属性' : 'Mask 属性' }}</ElButton><ElDropdown class="workspace-more" trigger="click"><ElButton size="small">更多</ElButton><template #dropdown><ElDropdownMenu><template v-if="external"><ElDropdownItem :disabled="scanning" @click="openLocalFiles()">添加影像</ElDropdownItem><ElDropdownItem :disabled="scanning" @click="openLocalFolder">打开文件夹</ElDropdownItem><ElDropdownItem :disabled="!source || scanning" @click="openLocalFiles(true)">添加 Mask</ElDropdownItem></template><ElDropdownItem v-else-if="!resultReview" :disabled="saving || moving" @click="patientImagesDialog = true">添加患者影像</ElDropdownItem><ElDropdownItem divided @click="togglePanel('left')">{{ leftOpen ? '收起影像' : '影像列表' }}</ElDropdownItem><ElDropdownItem @click="togglePanel('right')">{{ rightOpen ? '收起属性' : 'Mask 属性' }}</ElDropdownItem></ElDropdownMenu></template></ElDropdown><ElButton size="small" :icon="ArrowLeft" @click="backFromReading">返回</ElButton></div>
    </header>
    <div v-if="error || imageError" class="workspace-alert error-notice">{{ error || imageError }}</div>
    <div v-if="catalog?.warnings.length" class="warning-summary"><details><summary>{{ catalog.warnings.length }} 条导入提示</summary><p v-for="warning in catalog.warnings" :key="warning">{{ warning }}</p></details></div>
    <div class="workspace-body">
      <aside v-show="leftOpen" class="source-panel">
        <div class="rail-heading"><strong>影像</strong><button v-if="!external" class="icon-button" title="添加患者影像" aria-label="添加患者影像" :disabled="saving || moving" @click="patientImagesDialog = true">＋</button><span>{{ catalog?.sources.length || 0 }} 个序列</span><button v-if="external && catalog?.sources.length" class="icon-button" title="关闭全部影像" @click="clearExternal">×</button><ElButton v-if="!external" link :icon="RefreshRight" :loading="loading" :disabled="saving" @click="loadCatalog(selectedId, true)" /></div>
        <div class="source-list">
          <section v-for="group in groups" :key="group.stage">
            <h2>{{ group.label }}</h2>
            <button v-for="item in group.items" :key="item.id" class="source-card"
              :class="{ selected: item.id === selectedId }" :disabled="saving || moving"
              :aria-pressed="item.id === selectedId" :title="item.label" @click="selectSource(item.id)">
              <div>
                <b>{{ modalityLabels[item.kind] }}</b>
                <span v-if="item.stage !== 'original'">{{ item.is_current ? '已完成' : '历史' }}</span>
                <span v-if="external" class="remove-source" role="button" :aria-label="`关闭 ${item.label}`" @click.stop="removeExternal(item.id)">×</span>
              </div>
              <strong v-if="external || item.stage === 'original'">{{ item.label }}</strong>
              <small class="source-details">
                {{ item.image.shape.slice(0, 3).join(' × ') }}
                <span v-if="item.masks.length" class="has-masks">{{ item.masks.length }} 个掩膜</span>
              </small>
            </button>
          </section>
        </div>
        <div class="source-bottom">{{ external ? '本地文件 · 不上传患者库' : '原始影像 / 阶段结果' }}</div>
      </aside>
      <main class="viewer-panel">
        <template v-if="catalog?.sources.length">
          <div class="viewer-toolbar">
            <div class="tool-buttons">
              <ElButton v-for="item in tools" :key="item.id" size="small" :type="tool === item.id ? 'primary' : 'default'" :disabled="!imageReady || saving || moving" @click="tool = item.id">{{ item.label }}</ElButton>
              <ElButton size="small" :disabled="!canEdit || !!numericMove" @click="viewport?.undo()">撤销</ElButton>
              <ElButton size="small" :disabled="!source || !canEditSource || (!dirty && !numericMove)" title="还原当前影像的全部未保存掩膜修改" @click="source && restoreMaskEdits(source)">还原</ElButton>
              <div class="view-tools">
                <ElButton size="small" :type="showGrid ? 'primary' : 'default'" :aria-pressed="showGrid" title="定位线（G）" @click="showGrid = !showGrid">定位线</ElButton>
                <ElButton v-if="external" size="small" :disabled="!catalog.sources.length || saving || moving || !!numericMove" @click="saveWorkspace">导出全部影像与 Mask ZIP</ElButton>
              </div>
            </div>
            <ElRadioGroup :model-value="layout" size="small" :disabled="saving || moving" @update:model-value="changeLayout($event as typeof layout)"><ElRadioButton value="axial">单窗</ElRadioButton><ElRadioButton value="mpr">四视图</ElRadioButton><ElRadioButton value="compare">双窗</ElRadioButton></ElRadioGroup>
          </div>
          <div class="viewport-heading">
            <div class="viewport-title">
              <span class="series-title" :title="source?.label">{{ modalityLabels[source?.kind || 'other'] }} · {{ source?.label }}</span>
              <span v-if="primaryRange.caption" class="range-caption" :title="primaryRange.caption.title">{{ primaryRange.caption.label }}</span>
            </div>
            <DwiFrameControl :source="source" :frame-index="imageReady ? frame - 1 : undefined" :disabled="!imageReady || imageLoading || saving || moving" @select="viewport?.setFrame($event)" />
            <span v-if="eraseTarget" class="erase-target" :title="eraseTarget.name">擦除 · {{ eraseTarget.name }}</span>
            <span :class="{ 'dirty-label': dirty }">{{ dirty ? '修改未保存' : canEdit ? '可编辑' : '' }}</span>
          </div>
          <div class="viewport-grid" :class="{ comparison: layout === 'compare' }">
            <div class="primary-viewport" @pointerenter="activeWindow = 'primary'" @pointerdown.capture="selectedPane = 'primary'" @focusin="selectedPane = 'primary'">
              <div v-if="layout==='compare'" class="comparison-header"><span>{{ modalityLabels[source?.kind||'other'] }} · {{ source?.label }}</span><button class="link-views" :class="{'is-linked':comparisonLinked}" :disabled="!comparisonGeometry" :aria-pressed="comparisonLinked" :title="comparisonGeometry ? (comparisonLinked ? '关闭位置联动' : '开启位置联动') : '缺少可用的共同空间或配准变换'" @click="linkViews=!linkViews">{{ comparisonLinked?'位置联动':'独立浏览' }}</button></div>
              <ReadingViewport ref="viewport" :move-group-ids="numericMoveEnabled && canEditSource && tool === 'navigate' ? moveSelection : undefined" @group-offset="publishNumericMove" :source="source" :prostate-range="primaryRange.extent" :layout="layout === 'mpr' ? 'mpr' : 'axial'" :active="layout!=='compare'||activeWindow==='primary'" :tool="saving || moving || numericMove || (!canEdit && ['brush', 'erase', 'mask-move'].includes(tool)) ? 'navigate' : tool" :zone="zone" :brush-size="brushSize" :opacity="opacity" :visible-zones="visibleZones" :selected-mask-id="selectedMaskId" :visible-mask-ids="visibleMaskIds" :mask-colors="maskColors" :show-grid="showGrid" :color-map="colorMap" @active="activeWindow='primary'" @ready="ready" @display="displayChanged" @position="positionChanged" @probe="probeChanged" @changed="dirty = $event" @notice="ElMessage.warning($event)" @error="onImageError" @loading="imageLoading = $event" />
              <span v-if="outsidePane === 'primary'" class="comparison-position-note">联动位置超出主窗影像范围</span>
            </div>
            <div v-if="layout === 'compare'" class="comparison-viewport" @pointerenter="activeWindow = 'compare'" @pointerdown.capture="selectedPane = 'compare'" @focusin="selectedPane = 'compare'">
              <div class="comparison-header">
                <ElSelect v-model="compareId" placeholder="选择对照影像" aria-label="对照影像"><ElOption v-for="item in catalog.sources.filter(item=>item.id!==selectedId)" :key="item.id" :value="item.id" :label="`${modalityLabels[item.kind]} · ${item.label}`" /></ElSelect>
                <span v-if="secondaryRange.caption" class="range-caption" :title="secondaryRange.caption.title">{{ secondaryRange.caption.label }}</span>
                <DwiFrameControl :source="compareSource" :frame-index="compareFrame" :disabled="compareFrame === undefined || compareLoading" @select="compareViewport?.setFrame($event)" />
              </div>
              <ReadingViewport ref="compareViewport" :source="compareSource" :prostate-range="secondaryRange.extent" layout="axial" :active="activeWindow==='compare'" :tool="['brush', 'erase', 'mask-move'].includes(tool) ? 'navigate' : tool" :zone="zone" :brush-size="brushSize" :opacity="opacity" :visible-zones="compareVisibleZones" :selected-mask-id="selectedMaskId" :visible-mask-ids="compareVisibleMaskIds" :mask-colors="maskColors" :show-grid="showGrid" :color-map="compareColorMap" @active="activeWindow='compare'" @probe="probeChanged" @ready="compareFrame = $event.frameIndex; compareDisplayChanged($event)" @display="compareDisplayChanged" @loading="compareLoading = $event" @error="ElMessage.error($event)" />
              <span v-if="outsidePane === 'compare'" class="comparison-position-note">联动位置超出对照影像范围</span>
            </div>
          </div>
        </template>
        <section v-else class="empty-workspace" v-loading="loading"><span class="empty-mark">P</span><h1>{{ external ? '打开影像，开始阅片' : '暂无可用影像' }}</h1><p>支持 NIfTI、DICOM、文件夹和 ZIP；导入时指定影像与 Mask 的对应关系。</p><div class="open-buttons"><ElButton v-if="external" type="primary" :loading="scanning" @click="openLocalFiles()">打开影像文件</ElButton><ElButton v-if="external" @click="openLocalFolder">打开文件夹</ElButton><ElButton v-else @click="backFromReading">返回</ElButton></div><small>也可以将文件或文件夹拖到这里</small></section>
      </main>
      <aside v-show="rightOpen" class="controls-panel"><div class="control-settings"><ReadingDataProbe :probe="probe" :source="probeSource || source" />
        <section class="control-section mask-layers">
          <div class="section-title"><h2>掩膜图层 显示</h2><span>{{ maskItems.length }}</span></div>
          <div v-if="external" class="local-mask-actions">
            <ElButton size="small" :disabled="!source || scanning" @click="openLocalFiles(true)">添加 Mask</ElButton>
            <ElButton size="small" :loading="creatingMask" :disabled="!source || !imageReady || saving" @click="createLocalMask">新建 Mask</ElButton>
          </div>
          <ElCheckboxGroup v-model="visibleMaskIds" :disabled="saving || moving" @change="rememberVisibleMasks">
            <div v-for="item in maskItems" :key="item.id" class="mask-row" :class="{ 'mask-selected': selectedMaskId === item.id }">
              <ElCheckbox :value="item.id" :aria-label="`显示 ${item.name}`" />
              <button class="mask-name" :title="item.name" :disabled="moving || saving" @click="selectedMaskId = item.id">
                <i :style="{ background: item.color }" />{{ item.name }}
              </button>
              <input class="mask-color" type="color" :disabled="saving || moving" :value="item.color" :aria-label="`${item.name} 颜色`"
                @input="maskColors[item.id] = ($event.target as HTMLInputElement).value" />
            </div>
          </ElCheckboxGroup>
          <div class="inline-control opacity-control">
            <label class="control-label">叠加透明度</label>
            <div class="inline-slider">
              <ElSlider v-model="opacity" :min="0" :max="1" :step=".05" :disabled="!source?.masks.length" aria-label="标注透明度" />
              <span>{{ Math.round(opacity * 100) }}%</span>
            </div>
          </div>
          <p v-if="!source?.masks.length">添加 Mask 文件后，在导入确认中关联到当前影像。</p>
        </section>
        <section class="control-section">
          <h2>掩膜编辑</h2>
          <div class="mask-edit-tools">
            <ElButton size="small" :type="brushActive ? 'primary' : 'default'"
              :aria-pressed="brushActive" :disabled="!canEdit" @click="tool = brushActive ? 'navigate' : brushMode">{{ brushActive ? '画刷：开' : '画刷：关' }}</ElButton>
            <ElButton size="small" :type="tool === 'brush' ? 'primary' : 'default'" :aria-pressed="tool === 'brush'" :disabled="!canEdit || !brushActive" title="涂抹（B）" @click="tool = 'brush'">涂抹</ElButton>
            <ElButton size="small" :type="tool === 'erase' ? 'primary' : 'default'" :aria-pressed="tool === 'erase'" :disabled="!canEdit || !brushActive" title="擦除（E）" @click="tool = 'erase'">擦除</ElButton>
          </div>
          <div class="mask-edit-fields">
            <div class="inline-control">
              <label class="control-label">编辑掩膜</label>
              <ElSelect v-model="selectedMaskId" :disabled="!source?.masks.length || moving || saving" aria-label="编辑掩膜"><ElOption v-for="item in maskItems" :key="item.id" :value="item.id" :label="item.name" /></ElSelect>
            </div>
            <div class="inline-control">
              <label class="control-label">笔刷直径</label>
              <div class="inline-slider">
                <ElSlider v-model="brushSize" :min="1" :max="30" :disabled="!canEdit" aria-label="笔刷直径，单位毫米" />
                <span>{{ brushSize }} mm</span>
              </div>
            </div>
          </div>
        </section>
        <section v-if="source?.masks.length" class="control-section mask-move-settings">
          <h2>掩膜平移</h2>
          <div class="move-target-row">
            <ElButton size="small" :type="numericMoveEnabled ? 'primary' : 'default'" :aria-pressed="numericMoveEnabled"
              :disabled="numericMoveEnabled ? moving || saving : !canEdit" @click="setNumericMoveEnabled(!numericMoveEnabled)">{{ numericMoveEnabled ? '平移：开' : '平移：关' }}</ElButton>
            <ElSelect :model-value="moveTarget" size="small" clearable placeholder="选择掩膜组" aria-label="平移掩膜组"
              :disabled="!numericMoveEnabled || !canEditSource" @change="chooseMoveGroup($event || '')">
              <ElOption :key="source.id" :value="source.id" :label="moveGroupName(source)" />
            </ElSelect>
          </div>
          <div class="move-inputs" role="group" aria-label="掩膜位移，单位体素">
            <div v-for="{ index, label } in moveAxes" :key="label" class="move-axis">
              <label :for="`mask-offset-${label}`">{{ label }}</label>
              <div class="move-stepper">
                <button type="button" :aria-label="`${label} 轴减 1 体素`" :disabled="!canAdjustMove || moveOffset[index] <= -moveDimensions[index]" @click="setMoveOffset(index, moveOffset[index] - 1)">−</button>
                <input :id="`mask-offset-${label}`" type="number" step="1" :min="-moveDimensions[index]" :max="moveDimensions[index]" placeholder="0" :value="numericMove ? moveOffset[index] : ''" :disabled="!canAdjustMove"
                  :aria-label="`${label} 轴位移，单位体素`" @input="inputMoveOffset(index, $event)" @blur="($event.target as HTMLInputElement).value = numericMove ? String(moveOffset[index]) : ''" />
                <button type="button" :aria-label="`${label} 轴加 1 体素`" :disabled="!canAdjustMove || moveOffset[index] >= moveDimensions[index]" @click="setMoveOffset(index, moveOffset[index] + 1)">+</button>
              </div>
            </div>
          </div>
          <div class="move-actions" :class="{ 'has-preview': !!numericMove }">
            <ElButton size="small" type="primary" :disabled="!numericMove || !canAdjustMove" @click="applyNumericMove">应用位移</ElButton>
            <ElButton v-if="numericMove" size="small" :disabled="moving" @click="clearNumericMove()">取消预览</ElButton>
          </div>
          <p v-if="numericMove" role="status">应用或取消预览后可保存。Esc 取消预览。</p>
          <p v-else-if="numericMoveEnabled">{{ moveTarget ? '拖动图中选框，或输入体素位移。' : '位移以体素计。' }}</p>
        </section>
        <section v-if="showDisplayRangePanel && activeRange.extent" class="control-section start-positions">
          <div class="section-title"><h2>显示范围</h2>
            <ElButton v-if="activeRange.manual" link size="small" @click="displayExtensions.delete(activeRange.key)">恢复自动范围</ElButton>
          </div>
          <div class="start-position-row range-labels"><span></span><span v-for="edge in rangeEnds" :key="edge.key">{{ edge.label }}</span></div>
          <div class="start-position-row">
            <span>{{ activeRange.label }}</span>
            <input v-for="edge in rangeEnds" :key="edge.key" type="number" step="1"
              :min="edge.key === 'end' ? activeRange.automatic?.end : 1"
              :max="edge.key === 'start' ? activeRange.automatic?.start : activeRange.order?.count"
              :value="displayLimitText(edge.key)" @input="limitInputDraft = { key: activeRange.key, edge: edge.key, text: ($event.target as HTMLInputElement).value }" placeholder="—" :aria-label="activeRange.label + ' ' + edge.label"
              :disabled="!activeRange.limits" @change="changeDisplayLimit(edge.key, $event)" @blur="changeDisplayLimit(edge.key, $event)"
              @keydown.enter="($event.target as HTMLInputElement).blur()" />
          </div>
          <p v-if="activeRange.manual && activeRange.automatic">掩膜覆盖：第 {{ activeRange.automatic.start }}–{{ activeRange.automatic.end }} 层</p>
        </section>
        <section class="control-section display-settings">
          <div class="section-title">
            <h2>图像显示<span v-if="layout === 'compare'" class="display-modality">{{ activeRange.label }}</span></h2>
            <ElButton link size="small" :disabled="!displayReady" @click="displayViewport?.reset()">重置视图</ElButton>
          </div>
          <ElRadioGroup v-model="displayColorMap" size="small" class="color-presets"><ElRadioButton value="grayscale">灰度</ElRadioButton><ElRadioButton value="pet-hot">PET 热色</ElRadioButton></ElRadioGroup>
          <div class="window-inputs compact-window-controls">
            <ElButton size="small" :type="tool === 'window' ? 'primary' : 'default'" :aria-pressed="tool === 'window'"
              :disabled="!displayReady" title="在影像上拖动调窗（W）" @click="tool = tool === 'window' ? 'navigate' : 'window'">调窗</ElButton>
            <label><span>窗宽 <small>W</small></span><input type="number" step="any" min=".01" :value="windowInputText('width')" @input="stageWindowInput('width', $event)" :disabled="!displayReady" aria-label="窗宽" @change="editWindowValue('width', $event)" @blur="editWindowValue('width', $event)" @keydown.enter="($event.target as HTMLInputElement).blur()" /></label>
            <label><span>窗位 <small>L</small></span><input type="number" step="any" :value="windowInputText('center')" @input="stageWindowInput('center', $event)" :disabled="!displayReady" aria-label="窗位" @change="editWindowValue('center', $event)" @blur="editWindowValue('center', $event)" @keydown.enter="($event.target as HTMLInputElement).blur()" /></label>
            <ElButton size="small" :disabled="!displayReady" title="自动设置当前影像的窗宽与窗位" @click="displayViewport?.autoWindow()">自动</ElButton>
          </div>
          <template v-if="frames > 1 && source?.kind !== 'dwi'"><label class="control-label">体积 / 时相</label><ElInputNumber v-model="frame" :min="1" :max="frames" :disabled="!imageReady || saving" controls-position="right" aria-label="体积或时相" @change="viewport?.setFrame(frame - 1)" /></template></section>

      </div>
      <section v-if="external || source?.editable || entryMode === 'history' || source?.stage === 'prediction'" class="control-section result-actions">
        <ElButton v-if="external || (entryMode !== 'history' && source?.editable)" type="primary" :disabled="!!numericMove || (external ? !catalog?.sources.length || moving : !canEdit || !dirty)" :loading="saving && !remapping" @click="save">保存修改</ElButton>
        <ElButton v-if="showMriRemap" :disabled="!canRemap" :loading="remapping"
          title="保存当前 MRI 掩膜，并按各模态的空间变换更新本次对齐的全部目标掩膜" @click="remapMri">用修改后的 MRI 掩膜重新映射</ElButton>
        <template v-if="external">
          <p v-if="canWriteLocalMaskFiles">保存修改或 Ctrl+S 可写回 Mask 文件。新建或 ZIP 内的 Mask 首次保存时需要选择位置。</p>
          <p v-else>保存修改或 Ctrl+S 会下载工作区 ZIP，内含影像和修改后的 Mask。下载完成后可重新导入此 ZIP。</p>
        </template>
        <template v-else>
          <p v-if="entryMode === 'history'">历史版本仅供查看。</p>
          <p v-else-if="source?.stage === 'prediction'">可在此查看风险评估参考影像。</p>
        </template>
        <p v-if="saveProgress">{{ saveProgress }} <ElButton v-if="workspaceSaveController" link size="small" @click="workspaceSaveController?.abort()">取消</ElButton></p>
      </section></aside>
    </div>
    <footer class="workspace-status"><span>{{ moving ? '正在应用 Mask 平移…' : scanning ? scanMessage : imageLoading && !imageReady ? '正在准备影像…' : dirty ? 'Mask 已修改' : `${catalog?.sources.length || 0} 个序列 · 滚轮翻片 · Ctrl + 滚轮缩放` }}</span><span>{{ external ? '本标签本地工作区' : '患者检查' }} · R 右 / L 左 / A 前 / P 后 / S 上 / I 下</span></footer>
    <div v-if="scanning" class="local-import-progress"><span>{{ scanMessage }} · {{ scanCompleted }} / {{ scanTotal }}</span><ElButton link @click="scanController?.abort()">取消</ElButton><ElProgress :percentage="scanTotal ? Math.min(100, Math.round(scanCompleted / scanTotal * 100)) : 0" :show-text="false" /></div>
    <ElDialog :model-value="pendingImport.length > 0" title="确认导入文件" width="min(1080px, 94vw)" class="reading-import-dialog" :close-on-click-modal="false" :close-on-press-escape="!importing" :show-close="!importing" @close="cancelImport">
      <p class="import-description">选择影像或 Mask，并将掩膜关联到对应影像。确认时会校验尺寸和空间坐标。</p><div class="import-table"><div class="import-row import-head"><span>选择 / 文件</span><span>作为</span><span>类型 / 对应影像</span><span>尺寸</span></div><div v-for="row in pendingImport" :key="row.id" class="import-row"><label class="import-file"><input v-model="row.selected" type="checkbox" :disabled="importing" /><span :title="row.source.label">{{ row.source.label }}</span></label><select v-model="row.role" :disabled="!row.selected || importing"><option value="image">影像</option><option value="mask" :disabled="!!row.source.image.dicomFiles">Mask</option></select><select v-if="row.role === 'image'" v-model="row.kind" :disabled="!row.selected || importing"><option v-for="(name, kind) in modalityLabels" :key="kind" :value="kind">{{ name }}</option></select><select v-else v-model="row.targetId" :disabled="!row.selected || importing"><option value="">请选择对应影像</option><option v-for="item in imageTargets.filter(item => item.id !== row.source.id)" :key="item.id" :value="item.id">{{ item.label }}</option></select><small>{{ row.source.image.shape.slice(0, 3).join(' × ') }}</small></div></div><p v-for="warning in importWarnings" :key="warning" class="import-error">{{ warning }}</p><ElAlert v-if="importError" :title="importError" type="error" :closable="false" /><template #footer><ElButton :disabled="importing" @click="cancelImport">取消</ElButton><ElButton type="primary" :loading="importing" :disabled="!pendingImport.some(row => row.selected)" @click="confirmImport">导入选中数据</ElButton></template>
    </ElDialog>
  </div>
</template>

<style scoped>
.window-inputs.compact-window-controls{display:grid;grid-template-columns:auto repeat(2,minmax(0,1fr)) auto;gap:5px;align-items:end;margin-top:10px}.compact-window-controls .el-button{margin:0;padding-inline:7px;height:26px}.compact-window-controls input{min-width:0;height:26px}.display-modality{margin-left:7px;font-size:11px;color:#a8c7df}
.source-card .source-details{display:flex;align-items:baseline;flex-wrap:wrap;gap:2px 8px}
.view-tools{display:flex;align-items:center;gap:4px}
.mask-edit-fields{display:grid;gap:6px}
.inline-control{display:grid;grid-template-columns:5em minmax(0,1fr);align-items:center;gap:8px}
.inline-control .control-label{margin:0;white-space:nowrap}
.inline-slider{display:grid;grid-template-columns:minmax(0,1fr) 3.5em;gap:10px;align-items:center}
.inline-slider > span{color:#9db4ca;text-align:right;white-space:nowrap}
.opacity-control{margin-top:8px}
.mask-edit-tools{display:grid;grid-template-columns:auto 1fr 1fr;gap:6px;margin-bottom:8px}
.mask-edit-tools :deep(.el-button){margin:0;min-width:0}
.viewport-title{display:flex;align-items:center;flex:1;min-width:0;gap:10px}
.series-title{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#8dd6f4}
.range-caption,.comparison-header>.range-caption{flex:0 0 auto;color:#8ce3d6;font-variant-numeric:tabular-nums;white-space:nowrap}
.comparison-header>.el-select{flex:1;min-width:0}
.erase-target { min-width: 0; color: #9edcff; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.comparison-header{height:40px;min-height:40px;max-height:40px;flex:0 0 40px!important;display:flex;align-items:center;gap:10px;padding:4px 7px;box-sizing:border-box;background:#111d2c;border-bottom:1px solid #2c4056;font-size:11px;line-height:1.4}.comparison-header>span{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:#96b3d0}.comparison-header .el-select{width:100%;min-width:0}.primary-viewport,.comparison-viewport{position:relative}.comparison-position-note{position:absolute;top:78px;left:50%;transform:translateX(-50%);background:#182b3ee6;color:#aac2dc;border-radius:4px;padding:6px 10px;font-size:11px;white-space:nowrap;pointer-events:none}.link-views{border:1px solid #354c65;border-radius:4px;background:transparent;color:#829bb7;font-size:10px;padding:4px 7px;white-space:nowrap;cursor:pointer}.link-views.is-linked{border-color:#337da4;color:#80d1ef;background:#173950}.link-views:disabled{cursor:default;opacity:.7}.display-settings .section-title{align-items:center;margin-bottom:12px}.display-settings .section-title h2{margin:0}.color-presets{display:flex;width:100%}.color-presets :deep(.el-radio-button){flex:1}.color-presets :deep(.el-radio-button__inner){width:100%;font-size:11px;padding:8px 6px;box-sizing:border-box}.window-inputs>label{display:block;min-width:0}.window-inputs>label>span{display:flex;justify-content:space-between;margin:0 1px 6px;font-size:11px;color:#8fa9c5}.window-inputs small{font:10px monospace;color:#627f9e}.window-inputs :deep(.el-input__wrapper){height:31px;box-sizing:border-box}.mask-move-settings .el-button{width:100%}
.reading-workspace{position:relative;scrollbar-color:#40556e #111c2b;scrollbar-width:thin}.reading-workspace :deep(*){scrollbar-width:thin;scrollbar-color:#40556e #111c2b}.reading-workspace :deep(*::-webkit-scrollbar){width:6px;height:6px}.reading-workspace :deep(*::-webkit-scrollbar-track){background:#111c2b}.reading-workspace :deep(*::-webkit-scrollbar-thumb){background:#40556e;border-radius:6px}.source-list,.control-settings{overscroll-behavior:contain}
.move-inputs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px;margin:10px 0}
.move-target-row{display:grid;grid-template-columns:auto minmax(0,1fr);align-items:center;gap:6px}
.move-target-row .el-select{min-width:0;width:100%}
.start-position-row{display:grid;grid-template-columns:3em repeat(2,minmax(0,1fr));align-items:center;gap:8px;margin-top:6px}
.range-labels{font-size:11px;color:#b9cde3}
.window-inputs input,.start-position-row input{width:100%;box-sizing:border-box;border:1px solid #3d5067;border-radius:4px;background:#142235;color:#eef5ff;padding:4px 8px;font:inherit;font-variant-numeric:tabular-nums}
.move-axis{min-width:0;text-align:center}
.move-axis label{display:block;margin-bottom:4px;color:#9ab7d4;font-size:11px}
.move-stepper{display:grid;grid-template-columns:17px minmax(0,1fr) 17px;align-items:stretch}
.move-stepper input,.move-stepper button{box-sizing:border-box;min-width:0;height:25px;margin:0;border:1px solid #34485f;background:#142235;color:#c5d9ef;font-size:11px}
.move-stepper input{width:100%;padding:2px 0;border-inline:0;text-align:center;appearance:textfield;font-variant-numeric:tabular-nums}
.move-stepper input::-webkit-inner-spin-button,.move-stepper input::-webkit-outer-spin-button{appearance:none;margin:0}
.move-stepper button{padding:0;cursor:pointer}
.move-stepper button:first-child{border-radius:4px 0 0 4px}
.move-stepper button:last-child{border-radius:0 4px 4px 0}
.move-stepper button:enabled:hover{background:#20364f}
.move-stepper :disabled{cursor:default;opacity:.5}
.move-actions{display:grid;grid-template-columns:minmax(0,1fr);gap:6px}
.move-actions.has-preview{grid-template-columns:repeat(2,minmax(0,1fr))}
.mask-move-settings>.el-button{padding:6px;font-size:10px}.workspace-more{display:none}.workspace-brand{flex-shrink:1!important;min-width:120px!important}.workspace-exit{flex-shrink:0}
.reading-workspace{--el-bg-color:#111d2c;--el-bg-color-overlay:#142234;--el-fill-color-blank:#111d2c;--el-fill-color-light:#1d2d40;--el-fill-color:#1d2d40;--el-border-color:#304156;--el-border-color-light:#2a394d;--el-border-color-lighter:#26364b;--el-text-color-primary:#dbe7f4;--el-text-color-regular:#bacadd;--el-text-color-secondary:#8295ad;--el-text-color-placeholder:#72849a;--el-disabled-bg-color:#152131;--el-disabled-border-color:#263449;--el-disabled-text-color:#566a82;height:100dvh;display:flex;flex-direction:column;overflow:hidden;background:#090f18;color:#c9d6e5;font-size:12px}.file-input{display:none}.workspace-topbar{height:58px;min-height:58px;display:flex;align-items:center;gap:22px;padding:0 16px;border-bottom:1px solid #263347;background:#101a29}.workspace-brand{display:flex;align-items:center;gap:10px;min-width:200px}.brand-tile{display:grid;place-items:center;width:30px;height:32px;border-radius:7px;background:#39bdf0;color:#082338;font-size:20px;font-weight:800}.workspace-brand strong{display:block;font-size:14px;font-weight:600;color:#edf5ff}.workspace-brand small{display:block;color:#7f94ad;font-size:10px;margin-top:3px;max-width:280px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.workspace-file-actions,.workspace-exit{display:flex;gap:7px;align-items:center}.workspace-exit{margin-left:auto}.reading-workspace .el-button{margin-left:0}.workspace-body{display:grid;grid-template-columns:220px minmax(0,1fr) 260px;flex:1;min-height:0;overflow:hidden}.left-closed .workspace-body{grid-template-columns:minmax(0,1fr) 260px}.right-closed .workspace-body{grid-template-columns:220px minmax(0,1fr)}.left-closed.right-closed .workspace-body{grid-template-columns:minmax(0,1fr)}.source-panel,.controls-panel{min-width:0;min-height:0;background:#101a29;display:flex;flex-direction:column;overflow:hidden}.source-panel{border-right:1px solid #263347}.controls-panel{border-left:1px solid #263347}.rail-heading{height:43px;min-height:43px;padding:0 14px;display:flex;align-items:center;gap:10px;border-bottom:1px solid #263347}.rail-heading strong{font-size:12px}.rail-heading>span{font-size:10px;color:#7f93ac;margin-left:auto}.icon-button{background:transparent;border:0;color:#9eb3cb;cursor:pointer;font-size:18px;padding:0 2px}.source-list{flex:1;overflow:auto;padding:0 9px 12px}.source-list h2{font-size:10px;color:#7790ad;margin:19px 7px 9px;font-weight:500}.source-card{display:block;width:100%;text-align:left;background:transparent;border:1px solid transparent;border-radius:5px;color:#c0d0e4;padding:11px 10px;cursor:pointer;margin-bottom:5px}.source-card:hover{background:#18283b}.source-card.selected{border-color:#3277a9;background:#123149}.source-card:disabled{cursor:wait}.source-card>div{display:flex;align-items:center;gap:6px;margin-bottom:6px}.source-card b{font-size:10px;color:#66cff5}.source-card span{font-size:10px;color:#8ca8c5}.source-card strong{display:block;font-size:11px;font-weight:500;line-height:1.6;overflow-wrap:anywhere}.source-card small{display:block;font-size:10px;color:#7d97b1;margin-top:4px;overflow-wrap:anywhere}.source-card .has-masks{color:#6dc6b0}.remove-source{margin-left:auto;font-size:17px!important;padding:0 2px}.source-bottom{padding:12px;color:#637e9c;font-size:10px;border-top:1px solid #263347}.viewer-panel{min-width:0;min-height:0;display:flex;flex-direction:column;background:#070d15}.viewer-toolbar{display:flex;justify-content:space-between;align-items:center;gap:12px;min-height:45px;padding:6px 10px;background:#131f2f;border-bottom:1px solid #27384d;box-sizing:border-box}.tool-buttons{display:flex;flex-wrap:wrap;gap:4px;align-items:center}.viewer-toolbar .el-button{padding:6px 10px;font-size:11px}.viewer-toolbar :deep(.el-radio-button__inner){padding:7px 9px;font-size:11px}.viewport-heading{height:32px;min-height:32px;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:0 12px;color:#91abc7;font-size:10px;box-sizing:border-box;border-bottom:1px solid #1d2d40}.dirty-label{color:#eab65f}.viewport-grid{display:flex;flex:1;min-height:0;min-width:0}.primary-viewport,.comparison-viewport{display:flex;flex:1;min-height:0;min-width:0;flex-direction:column}.primary-viewport>:deep(*),.comparison-viewport>:deep(:last-child){flex:1;min-height:0!important}.comparison-viewport{border-left:1px solid #35465b}.comparison-viewport>:deep(.el-select){padding:4px;flex:0}.slice-control{display:flex;align-items:center;gap:14px;min-height:42px;padding:0 12px;background:#101b2a;border-top:1px solid #26384c}.slice-control>span{min-width:68px;color:#8fb7da;font-size:11px}.slice-control .el-slider{flex:1;min-width:0}.local-mask-actions{display:flex;gap:6px;margin-bottom:12px}.control-settings{flex:1;overflow:auto;min-height:0}.control-section{padding:15px 15px 16px;border-bottom:1px solid #263347}.control-section h2{font-size:12px;margin:0 0 13px;font-weight:500;color:#c0d4eb}.section-title{display:flex;align-items:baseline;justify-content:space-between}.section-title>span{color:#607d9c}.mask-row{display:flex;align-items:center;gap:6px;padding:5px 7px;margin:3px -7px;border:1px solid transparent;border-radius:5px}.mask-selected{border-color:#377397;background:#143147}.mask-row .el-checkbox{height:25px;margin-right:0}.mask-name{display:flex;align-items:center;gap:7px;flex:1;min-width:0;border:0;background:transparent;color:#bdd1e9;font-size:11px;text-align:left;cursor:pointer;overflow-wrap:anywhere;padding:3px}.mask-name i{display:block;width:7px;height:7px;border-radius:2px;flex-shrink:0}.mask-color{width:19px;height:19px;border:0;padding:0;background:transparent;cursor:pointer;flex-shrink:0}.zone-row{display:flex;align-items:center;justify-content:space-between;height:31px}.zone-row small{font-size:10px;color:#6d88a5}.zone-row i{display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:6px}.zone-row :deep(.el-checkbox__label){font-size:11px;padding-left:6px}.control-label{display:flex;justify-content:space-between;color:#839fbd;font-size:10px;margin:12px 0 7px}.control-section p{font-size:10px;line-height:1.8;color:#6f89a5;margin:9px 0 0;overflow-wrap:anywhere}.control-section .el-input-number{width:100%}.control-section :deep(.el-input__inner){text-align:left;font-size:11px}.window-inputs{margin-top:12px;display:grid;grid-template-columns:1fr 1fr;gap:10px}.window-inputs .control-label{margin-top:0}.reset-button{margin-top:14px;width:100%}.result-actions{flex-shrink:0;border-bottom:0;border-top:1px solid #304156;background:#121e2d}.result-actions .el-button{width:100%;margin:0 0 8px;font-size:11px}.result-actions p{margin-top:2px}.workspace-status{display:flex;justify-content:space-between;gap:12px;align-items:center;min-height:25px;padding:0 13px;border-top:1px solid #263347;background:#0c1521;color:#6886a5;font-size:10px}.workspace-status>span:first-child{color:#70aecc}.workspace-alert{padding:7px 16px;background:#152a3c;border-bottom:1px solid #2a435a;color:#9cbbd6;font-size:11px;line-height:1.6}.error-notice{background:#3d212a;color:#ecb7bf}.warning-summary{padding:5px 16px;background:#312b20;color:#cdbb8f;font-size:11px}.warning-summary details[open]{max-height:100px;overflow:auto}.empty-workspace{display:flex;flex:1;flex-direction:column;justify-content:center;align-items:center;text-align:center;padding:30px;color:#9ab1cc}.empty-mark{width:60px;height:60px;display:grid;place-items:center;border:1px solid #2b4c6b;border-radius:16px;font-size:30px;color:#61caed;background:#11283a}.empty-workspace h1{font-size:21px;font-weight:500;margin:22px 0 8px;color:#d5e4f6}.empty-workspace p{font-size:12px;color:#7290ad;line-height:1.8}.empty-workspace small{color:#526c87;margin-top:23px;font-size:11px}.open-buttons{display:flex;gap:12px;margin-top:22px}.dragging-files::after{content:'松开以导入影像或 Mask';position:fixed;inset:70px 30px 40px;z-index:1900;display:grid;place-items:center;background:#102d46ed;border:2px dashed #49b6eb;border-radius:10px;pointer-events:none;color:#92dbff;font-size:22px}.local-import-progress{position:fixed;bottom:40px;left:50%;transform:translateX(-50%);width:min(500px,80vw);padding:12px 18px;background:#14263a;border:1px solid #32506b;border-radius:8px;z-index:10;box-shadow:0 8px 30px #0005}.local-import-progress>span{font-size:11px}.local-import-progress>.el-button{float:right}.import-description{margin:0 0 18px;font-size:12px;color:#7791ac}.import-table{max-height:55vh;overflow:auto}.import-row{display:grid;grid-template-columns:minmax(200px,2fr) 85px minmax(170px,1.5fr) 125px;align-items:center;gap:10px;padding:8px 0;border-bottom:1px solid #27374b}.import-head{color:#6fc8ef;font-size:11px;padding-top:0}.import-file{display:flex;align-items:center;gap:10px;min-width:0}.import-file>span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:12px}.import-file input{accent-color:#40bbed}.import-row select{min-width:0;width:100%;border:1px solid #34475e;background:#172438;border-radius:5px;color:#c7d8ed;padding:7px;font-size:12px}.import-row small{color:#99b0ca;font-size:11px}.import-dash{color:#536d88}.import-error{font-size:11px;color:#e5b87d}.reading-workspace :deep(.el-input__wrapper),.reading-workspace :deep(.el-select__wrapper){background:#142235}.reading-workspace :deep(.el-slider__runway){background:#293c53}.reading-workspace :deep(.el-slider__button){width:12px;height:12px;border-width:2px}.reading-workspace :deep(.el-slider__bar){height:4px}.reading-workspace :deep(.el-slider__runway){height:4px}
@media(max-width:1200px){.workspace-body{grid-template-columns:180px minmax(0,1fr) 230px}.left-closed .workspace-body{grid-template-columns:minmax(0,1fr) 230px}.right-closed .workspace-body{grid-template-columns:180px minmax(0,1fr)}.workspace-brand{min-width:170px}.workspace-topbar{gap:12px}.workspace-brand small{max-width:180px}.workspace-file-actions,.workspace-exit{gap:4px}.workspace-topbar .el-button{font-size:11px;padding:6px 9px}.viewer-toolbar{flex-wrap:wrap;gap:6px}.image-information{display:none}}
@media(max-width:850px){.workspace-topbar{min-height:52px;height:52px;padding:0 9px}.workspace-brand{min-width:125px}.workspace-brand small{display:none}.workspace-file-actions>.el-button:nth-child(3){display:none}.workspace-exit>.el-button{padding:5px 7px;font-size:10px}.workspace-body{grid-template-columns:150px minmax(0,1fr)}.left-closed .workspace-body{grid-template-columns:minmax(0,1fr)}.controls-panel{position:absolute;right:0;top:53px;bottom:25px;width:235px;z-index:5;box-shadow:-5px 0 20px #0005}.source-card{padding:9px 6px}.workspace-status>span:last-child{display:none}.import-row{grid-template-columns:180px 70px 210px 115px}.import-table{overflow:auto}.import-row{min-width:700px}}
@media(max-width:1050px){.workspace-more{display:inline-flex}.workspace-file-actions,.workspace-exit>.panel-toggle{display:none}.workspace-topbar{gap:8px}.workspace-brand{min-width:0!important}.workspace-brand small{max-width:200px}.workspace-body,.left-closed .workspace-body,.right-closed .workspace-body,.left-closed.right-closed .workspace-body{grid-template-columns:180px minmax(0,1fr)}.left-closed .workspace-body,.left-closed.right-closed .workspace-body{grid-template-columns:minmax(0,1fr)}.controls-panel{position:absolute;right:0;top:58px;bottom:25px;width:250px;z-index:5;box-shadow:-5px 0 20px #0005}.viewer-toolbar{flex-wrap:wrap}.result-actions{max-height:45%;overflow-y:auto}}
@media(max-width:720px){.workspace-body,.left-closed .workspace-body,.right-closed .workspace-body,.left-closed.right-closed .workspace-body{grid-template-columns:minmax(0,1fr)}.source-panel{position:absolute;left:0;top:52px;bottom:25px;width:min(230px,75%);z-index:6;box-shadow:5px 0 20px #0005}.controls-panel{top:52px;width:min(250px,80%)}.workspace-brand strong{font-size:12px}.workspace-brand small{display:none}.viewer-toolbar{padding:5px;gap:5px}.viewer-toolbar .el-button{padding:5px 7px}.viewport-heading{padding:0 7px}.workspace-status{padding:0 7px}}
/* Text contrast in the dark reading workspace, including the compact edit controls. */
.reading-workspace{--el-text-color-primary:#f0f5fc;--el-text-color-regular:#dde9f7;--el-text-color-secondary:#b5c7dc;--el-text-color-placeholder:#9bb0c8}
.control-section h2,.source-card strong,.rail-heading strong,.workspace-brand strong{color:#edf5ff}
.control-section .control-label,.control-section .inline-slider>span,.move-axis label,.start-position-row,.window-inputs>label>span,.control-section p,.source-card small,.source-bottom,.workspace-status{color:#b9cde3}
.control-section .mask-row,.control-section :deep(.el-select__selected-item),.control-section :deep(.el-input__inner),.move-stepper input,.move-stepper button{color:#e9f3ff}
.move-stepper :disabled{opacity:.72}
.controls-panel {
  --panel-inset: 8px;
  --panel-border: #3e536b;
  background: #0b1420;
}
.control-settings {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 7px 6px;
}
.control-settings > .control-section,
.control-settings > .data-probe {
  flex: none;
  min-width: 0;
  border: 1px solid var(--panel-border);
  border-radius: 6px;
  background: #142132;
}
.control-settings > .control-section {
  padding: 0 var(--panel-inset) 10px;
}
.control-settings > .data-probe { padding: 9px var(--panel-inset); }
.control-settings > .control-section > :is(h2, .section-title) {
  display: flex;
  align-items: center;
  min-height: 29px;
  box-sizing: border-box;
  margin: 0 calc(-1 * var(--panel-inset)) 9px;
  padding: 3px var(--panel-inset);
  border-bottom: 1px solid var(--panel-border);
  border-radius: 5px 5px 0 0;
  background: #24374c;
}
.control-settings > .control-section > h2,
.control-settings .section-title h2 {
  margin-block: 0;
  color: #f0f6fd;
  font-size: 13px;
  font-weight: 600;
}
.control-settings > .control-section > h2 { margin-bottom: 9px; }
.control-settings .section-title > span { color: #b5c9dd; }
.controls-panel > .result-actions { border-top: 1px solid #536a82; }
</style>
<style>
.reading-import-dialog.el-dialog{background:#101b2b;color:#c7d8ed;border:1px solid #34445c;--el-text-color-primary:#dce9f8;--el-text-color-regular:#b4c8de;--el-border-color:#34465c;--el-fill-color-blank:#162639;--el-bg-color:#142337}.reading-import-dialog .el-dialog__title{color:#dce9f8;font-size:17px}.reading-import-dialog .el-dialog__body{padding-top:10px}.reading-import-dialog .el-dialog__footer{border-top:1px solid #2b3c52;padding-top:17px}
</style>
