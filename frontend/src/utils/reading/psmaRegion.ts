import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../../api/client'
import type { HeatmapTarget } from '../../api/hotspots'
import { loadPsmaPetFrame, loadPsmaPetRange, loadPsmaRegionFrame, loadPsmaRegionMetadata, toNativePetIndex, type PsmaPetFrame, type PsmaRegionFrame, type PsmaRegionMetadata } from '../../api/psmaRegion'
import type { LegacyPsmaReader, LegacyPsmaSource } from './psmaLegacy'
import { intensityRange } from './volumeBudget'
import { IndexedNiftiUnavailable } from './indexedNiftiStore'

interface RegionContext {
  examinationId: number
  revision?: string
  legacy?: () => LegacyPsmaSource | undefined
  initialTarget?: () => HeatmapTarget | undefined
}

interface FrameRequest<Frame> {
  controller: AbortController
  frame: Promise<Frame>
}

interface PlaneCache<Frame> {
  frames: Map<number, Frame>
  pending: Map<number, FrameRequest<Frame>>
  lastSlice?: number
  bytes: number
}

interface RegionCache {
  examinationId: number
  revision: string
  metadata?: PsmaRegionMetadata
  petWindow?: [number, number]
  mri: PlaneCache<PsmaRegionFrame>
  pet: PlaneCache<PsmaPetFrame>
}

const sessionEpoch = ref(0)
const mriCacheLimit = 32 * 1024 * 1024
const petCacheLimit = 24 * 1024 * 1024
let cache: RegionCache | undefined

function planeCache<Frame>(): PlaneCache<Frame> {
  return { frames: new Map(), pending: new Map(), bytes: 0 }
}

function cancelPending<Frame>(entry: PlaneCache<Frame>, keep?: number) {
  for (const [slice, request] of entry.pending) {
    if (slice === keep) continue
    entry.pending.delete(slice)
    request.controller.abort()
  }
}

function clearCache() {
  if (!cache) return
  cancelPending(cache.mri)
  cancelPending(cache.pet)
  cache.mri.frames.clear()
  cache.pet.frames.clear()
  cache = undefined
}

/** Forget patient pixels and active requests when the authenticated session changes. */
export function resetPsmaRegionCache() {
  clearCache()
  sessionEpoch.value++
}

export function retainPsmaRegionForExamination(examinationId: number) {
  if (cache && cache.examinationId !== examinationId) resetPsmaRegionCache()
}

function cacheFor(examinationId: number, revision: string): RegionCache {
  if (cache?.examinationId === examinationId && cache.revision === revision) return cache
  clearCache()
  cache = { examinationId, revision, mri: planeCache(), pet: planeCache() }
  return cache
}

function applyMetadata(entry: RegionCache, metadata: PsmaRegionMetadata) {
  const previous = entry.metadata
  if (previous) {
    const mriLayout = (value: PsmaRegionMetadata) => JSON.stringify([
      value.mri_content_revision, value.local_volumes?.mri, value.mri_full_fov, value.mri_overlay_available,
      value.width, value.height, value.slices, value.crop_origin, value.mri_overlay_offset, value.local_volumes?.mask, value.local_volumes?.mapped, value.local_volumes?.support,
    ])
    if (mriLayout(previous) !== mriLayout(metadata)) entry.mri = planeCache()
    const petLayout = (value: PsmaRegionMetadata) => {
      const pet = value.native_pet
      return JSON.stringify([value.pet_full_fov, pet?.content_revision, value.local_volumes?.pet, pet?.width, pet?.height, pet?.slices, value.local_volumes?.['pet-mask']])
    }
    if (petLayout(previous) !== petLayout(metadata)) {
      entry.pet = planeCache()
      entry.petWindow = undefined
    }
  }
  entry.metadata = metadata
}

function usePlaneStack<Frame extends { slice: number }>(sizeOf: (frame: Frame) => number, limit: number,
  invalidate: (reason: unknown) => boolean) {
  const frame = shallowRef<Frame>()
  const requestedSlice = ref<number>()
  const busy = ref(false)
  const error = ref('')
  let store: PlaneCache<Frame> | undefined
  let info: { slices: number[]; load: (slice: number, signal: AbortSignal) => Promise<Frame> } | undefined
  let generation = 0
  let foregroundTimer: ReturnType<typeof setTimeout> | undefined

  function interrupt() {
    if (foregroundTimer !== undefined) clearTimeout(foregroundTimer)
    foregroundTimer = undefined
    return ++generation
  }

  function clear() {
    interrupt()
    if (store) cancelPending(store)
    store = undefined
    info = undefined
    frame.value = undefined
    requestedSlice.value = undefined
    busy.value = false
    error.value = ''
  }

  function remember(entry: PlaneCache<Frame>, value: Frame) {
    const bytes = sizeOf(value)
    if (bytes > limit || entry.frames.has(value.slice)) return
    entry.frames.set(value.slice, value)
    entry.bytes += bytes
    const pivot = requestedSlice.value ?? value.slice
    while (entry.bytes > limit) {
      const furthest = [...entry.frames.keys()].reduce((current, candidate) =>
        Math.abs(candidate - pivot) > Math.abs(current - pivot) ? candidate : current)
      entry.bytes -= sizeOf(entry.frames.get(furthest)!)
      entry.frames.delete(furthest)
    }
  }

  function readFrame(entry: PlaneCache<Frame>, current: NonNullable<typeof info>, slice: number) {
    const existing = entry.pending.get(slice)
    if (existing) return existing.frame
    const controller = new AbortController()
    const request = current.load(slice, controller.signal).then(value => {
      if (!controller.signal.aborted && store === entry) remember(entry, value)
      return value
    }).finally(() => {
      if (entry.pending.get(slice)?.controller === controller) entry.pending.delete(slice)
    })
    entry.pending.set(slice, { controller, frame: request })
    return request
  }

  function show(value: Frame, entry: PlaneCache<Frame>) {
    frame.value = value
    busy.value = false
    entry.lastSlice = value.slice
  }

  function select(slice: number, immediate = false) {
    const entry = store, current = info
    if (!entry || !current?.slices.includes(slice)) return
    const started = interrupt()
    requestedSlice.value = slice
    error.value = ''
    cancelPending(entry, slice)
    const previous = entry.frames.get(slice)
    if (previous) { show(previous, entry); return }

    busy.value = true
    const load = () => {
      foregroundTimer = undefined
      void readFrame(entry, current, slice).then(value => {
        if (started === generation) show(value, entry)
      }).catch(reason => {
        if (started !== generation || invalidate(reason)) return
        busy.value = false
        error.value = reason instanceof Error ? reason.message : '影像读取失败，请重试'
      })
    }
    if (immediate || entry.pending.has(slice)) load()
    else foregroundTimer = setTimeout(load, 0)
  }

  function initialize(entry: PlaneCache<Frame>, slices: number[], defaultSlice: number,
    load: (slice: number, signal: AbortSignal) => Promise<Frame>, resume = true) {
    store = entry
    info = { slices, load }
    const previous = entry.lastSlice
    select(resume && previous !== undefined && slices.includes(previous) ? previous : defaultSlice, true)
  }

  function setSlice(slice: number) {
    if (slice !== requestedSlice.value || error.value) select(slice)
  }

  function retry() {
    if (requestedSlice.value !== undefined) select(requestedSlice.value, true)
  }

  return { frame, requestedSlice, busy, error, clear, initialize, setSlice, retry }
}

export function usePsmaRegion(source: () => RegionContext | undefined, active: () => boolean) {
  const metadata = shallowRef<PsmaRegionMetadata>()
  const opening = ref(false)
  const preparingVolumes = ref(false), volumesReady = ref(false)
  const rangeLoading = ref(false), rangeError = ref('')
  const openError = ref('')
  const errorStatus = ref(0)
  let generation = 0
  let metadataRequest: AbortController | undefined
  let rangeRequest: AbortController | undefined
  let legacyReader: LegacyPsmaReader | undefined
  const mri = usePlaneStack<PsmaRegionFrame>(frame =>
    frame.mri.byteLength + frame.pet.byteLength + frame.mask.byteLength + frame.support.byteLength, mriCacheLimit, invalidate)
  const pet = usePlaneStack<PsmaPetFrame>(frame => frame.pixels.byteLength + (frame.mask?.byteLength ?? 0), petCacheLimit, invalidate)

  function clearView() {
    generation++
    metadataRequest?.abort()
    metadataRequest = undefined
    rangeRequest?.abort()
    rangeRequest = undefined
    rangeLoading.value = false
    rangeError.value = ''
    mri.clear()
    pet.clear()
    legacyReader?.dispose()
    legacyReader = undefined
    metadata.value = undefined
    opening.value = false
    preparingVolumes.value = false
    volumesReady.value = false
    openError.value = ''
    errorStatus.value = 0
  }

  function invalidate(reason: unknown) {
    const status = reason instanceof ApiError ? reason.status : 0
    errorStatus.value = status
    if (![401, 403, 404, 409].includes(status)) return false
    clearCache()
    clearView()
    openError.value = reason instanceof Error ? reason.message : '影像读取失败，请重试'
    errorStatus.value = status
    return true
  }

  async function open(examinationId: number, revision: string) {
    const started = ++generation
    const region = cacheFor(examinationId, revision)
    metadataRequest?.abort()
    const controller = new AbortController()
    metadataRequest = controller
    opening.value = true
    openError.value = ''
    errorStatus.value = 0
    try {
      let info = await loadPsmaRegionMetadata(examinationId, revision, controller.signal)
      if (started !== generation) return
      const legacy = source()?.legacy?.()
      if (info.legacy_region && legacy?.source_job_id) {
        const { prepareLegacyPsmaReader } = await import('./psmaLegacy')
        if (started !== generation) return
        const recovered = await prepareLegacyPsmaReader(examinationId, info, legacy, controller.signal)
        if (started !== generation) { recovered.dispose(); return }
        legacyReader = recovered
        info = recovered.metadata
      }
      if (!legacyReader && info.local_volumes) {
        const { hasLocalPsmaVolumes, stagePsmaVolumes, supportsPsmaStaging } = await import('./psmaLocal')
        if (started !== generation) return
        const canStage = hasLocalPsmaVolumes(info) && await supportsPsmaStaging()
        if (started !== generation) return
        if (canStage) {
          preparingVolumes.value = true
          try {
            const local = await stagePsmaVolumes(examinationId, info, controller.signal)
            if (started !== generation) { local.dispose(); return }
            legacyReader = local
            volumesReady.value = true
          } catch (error) {
            if (started !== generation) return
            if (!(error instanceof IndexedNiftiUnavailable)) throw error
          } finally { if (started === generation) preparingVolumes.value = false }
        }
      }
      // Retain a range already fetched for the same native PET version.
      const oldPet = region.metadata?.native_pet, newPet = info.native_pet
      if (oldPet?.range && oldPet.content_revision && newPet && oldPet.content_revision === newPet.content_revision) {
        info = { ...info, native_pet: { ...newPet, range: oldPet.range } }
      }
      applyMetadata(region, info)
      const target = source()?.initialTarget?.()
      const candidate = target && info.mri_overlay_available ? target.slice + info.mri_overlay_offset[2] : undefined
      const targetSlice = candidate !== undefined && info.slices.includes(candidate) ? candidate : undefined
      metadata.value = info
      mri.initialize(region.mri, info.slices, targetSlice ?? info.default_slice, legacyReader?.mri
        ?? ((slice, signal) => loadPsmaRegionFrame(examinationId, info, slice, signal)), targetSlice === undefined)
      const nativePet = info.native_pet
      if (info.pet_full_fov && nativePet) {
        const targetPoint = targetSlice !== undefined ? target?.mri_index : undefined
        const point = targetPoint?.length === 3 ? targetPoint.map((value, axis) => value + info.mri_overlay_offset[axis])
          : [(info.width - 1) / 2, (info.height - 1) / 2, mri.requestedSlice.value ?? info.default_slice]
        const position = toNativePetIndex(nativePet, point)
        const linked = position ? Math.round(position[2]) : -1
        const matched = nativePet.slices.includes(linked)
        const readPet = legacyReader?.pet ?? ((slice: number, signal: AbortSignal) =>
          loadPsmaPetFrame(examinationId, revision, nativePet, slice, signal))
        pet.initialize(region.pet, nativePet.slices, matched ? linked : nativePet.default_slice, async (slice, signal) => {
          const data = await readPet(slice, signal)
          if (!signal.aborted && !region.petWindow) {
            // Keep the native display window stable while scrolling. Work on a
            // copy so invalid pixels are never replaced in the original frame.
            region.petWindow = data.window
            if (!region.petWindow) {
              const { windowLow, windowHigh } = intensityRange(data.pixels.slice())
              const center = windowLow / 2 + windowHigh / 2
              const halfWidth = Math.max(1, windowHigh - windowLow) / 2
              region.petWindow = [center - halfWidth, center + halfWidth]
            }
          }
          return { ...data, window: region.petWindow }
        }, !matched)
      }
    } catch (reason) {
      if (started !== generation || invalidate(reason)) return
      openError.value = reason instanceof Error ? reason.message : '影像读取失败，请重试'
    } finally {
      if (metadataRequest === controller) metadataRequest = undefined
      if (started === generation) {
        opening.value = false
        preparingVolumes.value = false
      }
    }
  }

  async function requestFullRange() {
    const scope = source(), info = metadata.value, native = info?.native_pet
    if (!active() || !scope?.revision || !info || !native || native.range || rangeRequest) return
    const region = cacheFor(scope.examinationId, scope.revision)
    const controller = new AbortController()
    rangeRequest = controller
    rangeLoading.value = true
    rangeError.value = ''
    try {
      const range = await loadPsmaPetRange(scope.examinationId, scope.revision, controller.signal)
      if (!controller.signal.aborted && metadata.value === info && cache === region) {
        metadata.value = region.metadata = { ...info, native_pet: { ...native, range } }
      }
    } catch (reason) {
      if (controller.signal.aborted || invalidate(reason)) return
      rangeError.value = reason instanceof Error ? reason.message : '完整摄取范围不可读取，请重试'
    } finally {
      if (rangeRequest === controller) {
        rangeRequest = undefined
        rangeLoading.value = false
      }
    }
  }

  function retry() {
    const context = source()
    if (!active() || !context?.revision) return
    if (metadata.value) mri.retry()
    else void open(context.examinationId, context.revision)
  }

  function retryPet() {
    const context = source()
    if (!active() || !context?.revision) return
    if (errorStatus.value !== 422) { pet.retry(); return }
    clearView()
    void open(context.examinationId, context.revision)
  }

  watch([() => source()?.examinationId, () => source()?.revision, active], ([exam, revision, opened], [previousExam, previousRevision]) => {
    if (cache && ((exam !== undefined && exam !== cache.examinationId)
      || (revision !== undefined && revision !== cache.revision)
      || (previousExam === exam && previousRevision && revision === undefined))) clearCache()
    clearView()
    if (opened && exam !== undefined && revision) void open(exam, revision)
  }, { immediate: true, flush: 'sync' })
  watch(sessionEpoch, clearView, { flush: 'sync' })
  onScopeDispose(() => {
    clearView()
    // Keep the last navigation position, releasing patient pixels on route exit.
    if (cache) for (const stack of [cache.mri, cache.pet]) {
      stack.frames.clear()
      stack.bytes = 0
    }
  })

  const busy = computed(() => opening.value || mri.busy.value)
  const error = computed(() => openError.value || mri.error.value)
  return { metadata, opening, preparingVolumes, volumesReady, frame: mri.frame, requestedSlice: mri.requestedSlice, busy, error, errorStatus, setSlice: mri.setSlice, retry,
    petFrame: pet.frame, requestedPetSlice: pet.requestedSlice, petBusy: pet.busy, petError: pet.error,
    setPetSlice: pet.setSlice, retryPet, rangeLoading, rangeError, requestFullRange }
}
