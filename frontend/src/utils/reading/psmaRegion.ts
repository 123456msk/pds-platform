import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../../api/client'
import { loadPsmaPetFrame, loadPsmaRegionFrame, loadPsmaRegionMetadata, toNativePetIndex, type PsmaPetFrame, type PsmaRegionFrame, type PsmaRegionMetadata } from '../../api/psmaRegion'
import type { LegacyPsmaReader, LegacyPsmaSource } from './psmaLegacy'

interface RegionContext {
  examinationId: number
  revision?: string
  legacy?: () => LegacyPsmaSource | undefined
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
      value.mri_content_revision, value.mri_full_fov, value.mri_overlay_available,
      value.width, value.height, value.slices, value.crop_origin, value.mri_overlay_offset, value.local_volumes?.mask, value.local_volumes?.mapped, value.local_volumes?.support,
    ])
    if (mriLayout(previous) !== mriLayout(metadata)) entry.mri = planeCache()
    const petLayout = (value: PsmaRegionMetadata) => {
      const pet = value.native_pet
      return JSON.stringify([value.pet_full_fov, pet?.content_revision, pet?.width, pet?.height, pet?.slices, value.local_volumes?.['pet-mask']])
    }
    if (petLayout(previous) !== petLayout(metadata)) entry.pet = planeCache()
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
  const opening = ref(false), preparedBytes = ref(0)
  const preparationStage = ref<'metadata' | 'images' | 'slices'>('metadata')
  const openError = ref('')
  const errorStatus = ref(0)
  let generation = 0
  let metadataRequest: AbortController | undefined
  let legacyReader: LegacyPsmaReader | undefined
  const mri = usePlaneStack<PsmaRegionFrame>(frame =>
    frame.mri.byteLength + frame.pet.byteLength + frame.mask.byteLength + frame.support.byteLength, mriCacheLimit, invalidate)
  const pet = usePlaneStack<PsmaPetFrame>(frame => frame.pixels.byteLength + (frame.mask?.byteLength ?? 0), petCacheLimit, invalidate)

  function clearView() {
    generation++
    metadataRequest?.abort()
    metadataRequest = undefined
    mri.clear()
    pet.clear()
    legacyReader?.dispose()
    legacyReader = undefined
    metadata.value = undefined
    opening.value = false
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
    preparedBytes.value = 0
    preparationStage.value = 'metadata'
    openError.value = ''
    errorStatus.value = 0
    try {
      let info = await loadPsmaRegionMetadata(examinationId, revision, controller.signal)
      if (started !== generation) return
      preparationStage.value = 'images'
      const legacy = source()?.legacy?.()
      if (info.legacy_region && legacy?.source_job_id) {
        const { prepareLegacyPsmaReader } = await import('./psmaLegacy')
        if (started !== generation) return
        const recovered = await prepareLegacyPsmaReader(examinationId, info, legacy, controller.signal)
        if (started !== generation) { recovered.dispose(); return }
        legacyReader = recovered
        info = recovered.metadata
      }
      if (info.local_volumes && typeof navigator.storage?.getDirectory === 'function' && typeof DecompressionStream === 'function') {
        const { stagePsmaVolumes } = await import('./psmaLocal')
        if (started !== generation) return
        const local = await stagePsmaVolumes(examinationId, info, controller.signal, bytes => {
          if (started === generation) preparedBytes.value = bytes
        })
        if (started !== generation) { local.dispose(); return }
        legacyReader = local
      } else if (info.local_volumes) {
        info = { ...info, local_volumes: undefined }
      }
      preparationStage.value = 'slices'
      applyMetadata(region, info)
      metadata.value = info
      mri.initialize(region.mri, info.slices, info.default_slice, legacyReader?.mri
        ?? ((slice, signal) => loadPsmaRegionFrame(examinationId, info, slice, signal)))
      const nativePet = info.native_pet
      if (info.pet_full_fov && nativePet) {
        const position = toNativePetIndex(nativePet, [(info.width - 1) / 2, (info.height - 1) / 2, mri.requestedSlice.value ?? info.default_slice])
        const linked = position ? Math.round(position[2]) : -1
        const matched = nativePet.slices.includes(linked)
        pet.initialize(region.pet, nativePet.slices, matched ? linked : nativePet.default_slice,
          legacyReader?.pet ?? ((slice, signal) => loadPsmaPetFrame(examinationId, revision, nativePet, slice, signal)), !matched)
      }
    } catch (reason) {
      if (started !== generation || invalidate(reason)) return
      openError.value = reason instanceof Error ? reason.message : '影像读取失败，请重试'
    } finally {
      if (metadataRequest === controller) metadataRequest = undefined
      if (started === generation) opening.value = false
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

  const preparing = computed(() => opening.value || (active() && !!metadata.value
    && !openError.value && !mri.error.value && !pet.error.value
    && (!mri.frame.value || (metadata.value.pet_full_fov && !!metadata.value.native_pet && !pet.frame.value))))
  const busy = computed(() => opening.value || mri.busy.value)
  const error = computed(() => openError.value || mri.error.value)
  return { metadata, opening, preparing, preparationStage, preparedBytes, frame: mri.frame, requestedSlice: mri.requestedSlice, busy, error, errorStatus, setSlice: mri.setSlice, retry,
    petFrame: pet.frame, requestedPetSlice: pet.requestedSlice, petBusy: pet.busy, petError: pet.error,
    setPetSlice: pet.setSlice, retryPet }
}
