// Synthetic frames exercise the regional reader without a browser or patient data.
import assert from 'node:assert/strict'
import { setTimeout as delay } from 'node:timers/promises'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'

const frontend = fileURLToPath(new URL('../', import.meta.url))
const bundle = await build({
  stdin: {
    contents: `export { effectScope, ref } from 'vue'; export { toNativePetIndex } from './src/api/psmaRegion'; export * from './src/utils/reading/psmaRegion'; export * from './src/utils/reading/psmaPresentation'`,
    resolveDir: frontend,
  },
  bundle: true,
  write: false,
  format: 'iife',
  globalName: 'regional',
  platform: 'browser',
  target: 'es2022',
  logOverride: { 'empty-import-meta': 'silent' },
  plugins: [{ name: 'legacy-source-fixture', setup(builder) {
    builder.onResolve({ filter: /loadVolume$/ }, args => args.importer.endsWith('psmaLocal.ts')
      ? { path: args.path, namespace: 'local-volume-fixture' } : undefined)
    builder.onLoad({ filter: /.*/, namespace: 'local-volume-fixture' }, () => ({
      contents: 'export const createStagedReadingSession = ({ image }) => fixtureStage(image)'
    }))
    builder.onResolve({ filter: /(?:api\/reading|loadVolume)$/ }, args => args.importer.endsWith('psmaLegacy.ts')
      ? { path: args.path, namespace: 'legacy-source-fixture' } : undefined)
    builder.onLoad({ filter: /.*/, namespace: 'legacy-source-fixture' }, args => ({ contents: args.path.endsWith('loadVolume')
      ? 'export const createReadingSession = ({ image }) => ({ load: options => fixturePlane(image.url, options.sliceIndex), dispose() {} }); export const createStagedReadingSession = createReadingSession'
      : 'export const readingApi = { catalog: fixtureCatalog }' }))
  } }],
})

const requests = []
const identity = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
const affineAt = (x, y, z) => identity.map((row, axis) => axis < 3 ? [...row.slice(0, 3), [x, y, z][axis]] : row)
const flippedPet = [[-1, 0, 0, 10], [0, 1, 0, 20], [0, 0, -1, 30], [0, 0, 0, 1]]
const sourceImage = (stage, kind, series_id, shape, affine_lps) => ({ stage, kind, series_id,
  job_id: stage === 'alignment' ? 40 : null,
  image: { url: `/api/${stage}/${kind}`, content_id: `${stage}-${kind}`, shape, spacing: [1, 1, 1], geometry: { affine_lps, spatial_verified: true } } })
const jobSources = [sourceImage('alignment', 't2w', 42, [5, 6, 24], affineAt(1, 1, 1)), sourceImage('alignment', 'pet', 43, [6, 9, 31], flippedPet)]
const originalSources = [sourceImage('original', 't2w', 42, [7, 8, 25], identity), sourceImage('original', 'pet', 43, [7, 9, 31], flippedPet)]
const context = vm.createContext({
  window: { setTimeout, clearTimeout, dispatchEvent() {} }, setTimeout, clearTimeout,
  document: { hidden: false, addEventListener() {} },
  AbortController, URLSearchParams, CustomEvent, DOMException, crypto: globalThis.crypto, navigator: {},
  fixtureCatalog(exam, jobId, seriesIds) {
    assert.equal(exam, 10)
    if (jobId) { assert.equal(jobId, 40); return Promise.resolve({ sources: jobSources }) }
    assert.deepEqual(Array.from(seriesIds), [42, 43])
    return Promise.resolve({ sources: originalSources })
  },
  fixturePlane(path, slice) {
    const [width, height] = originalSources.find(item => item.image.url === path).image.shape
    return Promise.resolve({ dimensions: [width, height, 1], sliceIndex: slice, pixels: new Float64Array(width * height).fill(100 + slice) })
  },
  fetch(path, { credentials, cache, signal }) {
    assert.equal(credentials, 'same-origin'); assert.equal(cache, 'no-store')
    const url = new URL(path, 'https://pds.test')
    const [, exam, pet, slice, range] = url.pathname.match(/^\/api\/examinations\/(\d+)\/hotspots\/regional(?:\/(pet\/)?(\d+)|\/(pet-range))?$/)
    if (slice === undefined && !range) assert.equal(url.searchParams.get('defer_range'), 'true')
    return new Promise((resolve, reject) => {
      signal.addEventListener('abort', () => reject(new DOMException('Cancelled', 'AbortError')), { once: true })
      requests.push({ exam: Number(exam), pet: !!pet, range: !!range, slice: slice === undefined ? undefined : Number(slice),
        revision: url.searchParams.get('revision'), signal, resolve })
    })
  },
})
vm.runInContext(bundle.outputFiles[0].text, context)
const { effectScope, ref, resetPsmaRegionCache, retainPsmaRegionForExamination, toNativePetIndex, usePsmaRegion,
  psmaSliceLabel, resolvePsmaFrames, psmaPlaneOrientation, psmaLpsPosition } = context.regional
const readyMetadata = revision => ({ revision, slices: Array.from({ length: 23 }, (_, index) => index), default_slice: 5,
  width: 2, height: 2, spacing: [.6, .8], crop_origin: [0, 0], mri_window: [0, 255], pet_range: [10, 50],
  mri_full_fov: true, mri_overlay_available: true, mri_overlay_offset: [0, 0, 0], mri_content_revision: 'mri-1',
  pet_full_range: [0, 150], pet_full_fov: true, empty_signal: false, intensity_label: '源 PET 摄取值',
  native_pet: { width: 3, height: 1, spacing: [2, 3], slices: Array.from({ length: 24 }, (_, index) => index),
    default_slice: 5, range: [0, 200], content_revision: 'pet-1',
    mri_to_pet_index: [[1, 0, 0, 10], [0, 1, 0, 5], [0, 0, 1, 0], [0, 0, 0, 1]] } })
const responseFor = rank => {
  const buffer = new ArrayBuffer(4 * 18)
  const view = new DataView(buffer)
  for (let index = 0; index < 4; index++) {
    view.setFloat64(index * 8, rank + index + .25, true)
    view.setFloat64((4 + index) * 8, rank + index + .75, true)
  }
  new Uint8Array(buffer, 64).set([1, 1, 0, 0, 1, 0, 1, 0])
  return new Response(buffer)
}
const petResponseFor = slice => new Response(new Float64Array([slice, NaN, slice + 100]))
const sent = (exam, slice, pet = false) => requests.filter(request => request.exam === exam && !request.range && request.pet === pet && request.slice === slice)
const latest = (exam, slice, pet = false) => sent(exam, slice, pet).at(-1)
async function until(check, message) {
  const deadline = Date.now() + 2000
  while (!check() && Date.now() < deadline) await delay(5)
  assert.ok(check(), message)
}
function mount(source, active) {
  const scope = effectScope()
  const reader = scope.run(() => usePsmaRegion(() => source.value, () => active.value))
  return { reader, close: () => scope.stop() }
}

const source = ref({ examinationId: 8, revision: 'first' })
const active = ref(false)
let { reader, close } = mount(source, active)
const visible = () => resolvePsmaFrames(
  { frame: reader.frame.value, slice: reader.requestedSlice.value, failed: !!reader.error.value },
  { frame: reader.petFrame.value, slice: reader.requestedPetSlice.value, failed: !!reader.petError.value })
assert.equal(psmaSliceLabel([16, 17, 18, 20], 18), '第 3 / 4 层')
assert.equal(psmaSliceLabel([16, 17, 18, 20], 19), undefined)
assert.equal(psmaSliceLabel(readyMetadata('first').slices, 22), '第 23 / 23 层')
assert.equal(requests.length, 0)
active.value = true
assert.equal(reader.opening.value, true)
assert.equal(latest(8).revision, 'first')
latest(8).resolve(Response.json(readyMetadata('first')))
await until(() => latest(8, 5), 'load the default source slice')
latest(8, 5).resolve(responseFor(5))
await until(() => reader.frame.value?.slice === 5 && latest(8, 5, true), 'MRI arrives first')
assert.equal(visible().mri?.slice, 5, 'display MRI while the first PET is still loading')
assert.equal(visible().pet, undefined)
assert.equal(reader.petBusy.value, true)
latest(8, 5, true).resolve(petResponseFor(5))
await until(() => visible().mri?.slice === 5 && visible().pet?.slice === 5, 'show both selected frames together')
assert.equal(reader.opening.value, false)
assert.deepEqual(Array.from(reader.petFrame.value.pixels), [5, NaN, 105])
assert.deepEqual(Array.from(toNativePetIndex(reader.metadata.value.native_pet, [1, 2, 3])), [11, 7, 3])
assert.equal(toNativePetIndex({ ...reader.metadata.value.native_pet, mri_to_pet_index: null }, [1, 2, 3]), undefined)
await delay(150)
assert.equal(requests.length, 3, 'no progressive background requests after initial display')
assert.equal(reader.frame.value.mri[0], 5.25)
assert.equal(reader.frame.value.pet[0], 5.75)
assert.deepEqual(Array.from(reader.frame.value.mask), [1, 1, 0, 0])
assert.deepEqual(Array.from(reader.frame.value.support), [1, 0, 1, 0])

reader.setSlice(7)
reader.setPetSlice(7)
assert.equal(reader.requestedSlice.value, 7)
assert.equal(reader.frame.value.slice, 5)
assert.equal(reader.busy.value, true)
assert.equal(reader.opening.value, false, 'scrolling uses only panel-local loading state')
await until(() => latest(8, 7) && latest(8, 7, true), 'linked selected frames are requested')
latest(8, 7).resolve(responseFor(7))
await until(() => reader.frame.value?.slice === 7, 'new MRI selected frame is ready')
assert.equal(visible().mri?.slice, 7)
assert.equal(visible().pet, undefined, 'hide the old PET while the matching new PET loads')
latest(8, 7, true).resolve(petResponseFor(7))
await until(() => visible().mri?.slice === 7 && visible().pet?.slice === 7, 'show the new pair')
reader.setSlice(5)
reader.setPetSlice(5)
assert.equal(visible().mri?.slice, 5, 'a previously viewed pair appears synchronously')
assert.equal(sent(8, 5).length, 1)

reader.setSlice(17)
await until(() => latest(8, 17), 'start the distant slice')
const stale = latest(8, 17)
reader.setSlice(21)
assert.equal(reader.frame.value.slice, 5, 'keep the previous pair until the requested slice returns')
assert.equal(stale.signal.aborted, true)
await until(() => latest(8, 21), 'start the newest request')
latest(8, 21).resolve(responseFor(21))
await until(() => reader.frame.value?.slice === 21, 'display only the newest pair')
stale.resolve(responseFor(17))
await delay(15)
assert.equal(reader.frame.value.slice, 21, 'a late response cannot overwrite the active slice')

close()
source.value = { examinationId: 8, revision: undefined }
;({ reader, close } = mount(source, active))
source.value = { examinationId: 8, revision: 'first' }
assert.equal(sent(8).length, 2, 'reopening revalidates the current source layout')
latest(8).resolve(Response.json(readyMetadata('first')))
await until(() => sent(8, 21).length === 2, 'route exit releases pixels and reopening restores the last navigation position')
latest(8, 21).resolve(responseFor(21))
await until(() => reader.frame.value?.slice === 21, 'unchanged metadata returns to the last slice')
assert.equal(sent(8, 21).length, 2)
await until(() => latest(8, 21, true), 'reopening matches native PET to the restored MRI slice')
latest(8, 21, true).resolve(petResponseFor(21))
await until(() => visible().pet?.slice === 21, 'the reopened pair is synchronized')

active.value = false
active.value = true
latest(8).resolve(Response.json({ ...readyMetadata('first'), mri_content_revision: 'mri-2' }))
await until(() => sent(8, 5).length === 2, 'changed MRI content drops the previous frame cache')
latest(8, 5).resolve(responseFor(5))
if (latest(8, 5, true)) latest(8, 5, true).resolve(petResponseFor(5))
await until(() => visible().mri?.slice === 5, 'the changed MRI loads with the cached PET default slice')

reader.setSlice(11)
const oldCount = sent(8, 11).length
await until(() => sent(8, 11).length > oldCount, 'request an uncached slice')
latest(8, 11).resolve(Response.json({ detail: '服务暂不可用' }, { status: 503 }))
await until(() => reader.errorStatus.value === 503, 'surface a transient failure')
assert.equal(visible().mri, undefined, 'a failed selection does not display an earlier MRI slice')
assert.equal(visible().pet?.slice, 5, 'a still-current PET may be inspected after an MRI error')
reader.retry()
assert.equal(sent(8, 11).length, oldCount + 2, 'retry the uncached slice')
latest(8, 11).resolve(Response.json({ detail: '热点已失效' }, { status: 409 }))
await until(() => reader.errorStatus.value === 409, 'surface stale result status for refresh')
assert.equal(reader.frame.value, undefined)
assert.equal(reader.metadata.value, undefined)

source.value = { examinationId: 9, revision: 'second' }
assert.equal(latest(9).revision, 'second')
const { mri_full_fov, pet_full_fov, ...legacyMetadata } = readyMetadata('second')
latest(9).resolve(Response.json({ ...legacyMetadata, slices: [16, 17, 18, 20], default_slice: 18, crop_origin: [8, 6], native_pet: null }))
await until(() => latest(9, 18), 'legacy regional pixels remain available without an original link')
latest(9, 18).resolve(responseFor(18))
await until(() => visible().mri?.slice === 18, 'draw the legacy regional heatmap')
assert.equal(reader.metadata.value.mri_full_fov, false, 'legacy region cannot be mislabelled as original')
assert.deepEqual(Array.from(reader.metadata.value.mri_overlay_offset), [-8, -6, 0])
active.value = false
active.value = true
latest(9).resolve(Response.json({ ...readyMetadata('second'), native_pet: null, pet_full_fov: false }))
await until(() => latest(9, 5), 'load only the new examination')
latest(9, 5).resolve(responseFor(5))
await until(() => visible().mri?.slice === 5, 'MRI is inspectable when native PET is unavailable')
assert.equal(visible().pet, undefined)
retainPsmaRegionForExamination(9)
assert.equal(reader.frame.value.slice, 5, 'stay cached while navigating within one examination')
retainPsmaRegionForExamination(10)
assert.equal(reader.frame.value, undefined, 'navigating to a different examination clears patient pixels')
reader.retry()
assert.equal(sent(9).length, 3)
resetPsmaRegionCache()
assert.equal(latest(9).signal.aborted, true, 'session changes cancel pending patient requests')

source.value = { examinationId: 10, revision: 'legacy', legacy: () => ({ source_job_id: 40, mri_size: [5, 6, 24],
  mri_to_pet_lps: affineAt(7, 20, 0), source_hashes: { 'mri.nii': 'alignment-t2w', 'pet.nii': 'alignment-pet' } }) }
latest(10).resolve(Response.json({ ...legacyMetadata, revision: 'legacy', slices: [16, 17, 18, 20], default_slice: 18,
  crop_origin: [2, 3], native_pet: null }))
await until(() => latest(10, 18), 'legacy ROI loads at the old index while displaying original geometry')
latest(10, 18).resolve(responseFor(18))
await until(() => visible().mri?.slice === 19 && visible().pet?.slice === 11, 'both full original frames and the saved heatmap are ready')
const recovered = reader.metadata.value
assert.equal(recovered.mri_full_fov, true)
assert.equal(recovered.pet_full_fov, true)
assert.equal(recovered.slices.length, 25)
assert.equal(recovered.native_pet.slices.length, 31)
assert.deepEqual(Array.from(recovered.mri_overlay_offset), [1, 1, 1])
assert.equal(visible().mri.mri[0], 119, 'whole MRI uses original pixels even beyond the legacy crop')
assert.equal(visible().mri.mask[4 * 7 + 3], 1, 'saved crop maps to the exact original MRI voxel')
assert.equal(visible().mri.pet[4 * 7 + 3], 18.75, 'saved uptake values survive the transfer unchanged')
assert.equal(visible().mri.mask[0], 0)
assert.deepEqual(Array.from(toNativePetIndex(recovered.native_pet, [2, 4, 19])), [1, 4, 11])
assert.deepEqual(Array.from(psmaLpsPosition(recovered.native_pet.affine_lps, [1, 4, 11])), [9, 24, 19])
assert.deepEqual({ ...psmaPlaneOrientation(recovered.native_pet.affine_lps) }, { left: 'L', right: 'R', top: 'A', bottom: 'P', plane: '轴位' })

// A browser that exposes OPFS but disables access can still browse versioned planes.
context.DecompressionStream = DecompressionStream
context.navigator.storage = { async getDirectory() { throw new DOMException('Access denied', 'SecurityError') } }
source.value = { examinationId: 11, revision: 'regional',
  initialTarget: () => ({id: 'T01', slice: 3, mri_index: [0, 0, 3]}) }
const regionalMeta = readyMetadata('regional')
regionalMeta.overlay_shape = [1, 1, 2]
regionalMeta.mri_overlay_offset = [1, 1, 4]
regionalMeta.native_pet.mask_shape = [1, 1, 2]
regionalMeta.native_pet.mask_offset = [2, 0, 7]
delete regionalMeta.native_pet.range
regionalMeta.local_volumes = Object.fromEntries(['mri', 'pet', 'mask', 'support', 'mapped', 'pet-mask'].map(role => [role, role]))
latest(11).resolve(Response.json(regionalMeta))
await until(() => latest(11, 7) && latest(11, 7, true), 'read the target MRI and matching PET planes')
assert.equal(sent(11, 5).length, 0, 'a target link does not request the default slice first')
latest(11, 7).resolve(responseFor(7))
await until(() => visible().mri?.slice === 7, 'display the MRI while PET loads')
const petBuffer = new ArrayBuffer(27)
new Float64Array(petBuffer, 0, 3).set([7, NaN, 107])
new Uint8Array(petBuffer, 24).set([0, 0, 1])
latest(11, 7, true).resolve(new Response(petBuffer))
await until(() => visible().pet?.slice === 7, 'show the native PET plane')
assert.deepEqual(Array.from(reader.petFrame.value.pixels), [7, NaN, 107])
assert.deepEqual(Array.from(reader.petFrame.value.mask), [0, 0, 1])
const window = Array.from(reader.petFrame.value.window)
assert.equal(requests.filter(r => r.exam === 11).length, 3, 'metadata and two planes are the initial requests')

const range = reader.requestFullRange()
const rangeRequest = requests.find(r => r.exam === 11 && r.range)
assert.ok(rangeRequest)
rangeRequest.resolve(Response.json({ range: [0, 382] }))
await range
assert.equal(reader.rangeLoading.value, false)
assert.deepEqual(Array.from(reader.metadata.value.native_pet.range), [0, 382])
await reader.requestFullRange()
assert.equal(requests.filter(r => r.exam === 11 && r.range).length, 1, 'the exact range is reused')

reader.setPetSlice(14)
await until(() => latest(11, 14, true), 'fetch only the newly selected PET plane')
const nextPet = new ArrayBuffer(27)
new Float64Array(nextPet, 0, 3).set([14, 0, 114])
latest(11, 14, true).resolve(new Response(nextPet))
await until(() => visible().pet?.slice === 14, 'display the independent PET layer')
assert.deepEqual(Array.from(reader.petFrame.value.window), window, 'native view window is stable when scrolling')

// Prepare every advertised matching asset before showing either staged viewport.
context.navigator.storage = { getDirectory() {} }
context.DecompressionStream = DecompressionStream
const downloads = [], storedVolumes = new Set()
let releaseLastVolume
const finalVolume = new Promise(resolve => { releaseLastVolume = resolve })
let preparingLastVolume = false
context.fixtureStage = image => {
  const url = new URL(image.url, 'https://pds.test')
  const role = url.pathname.split('/').at(-1)
  assert.equal(url.searchParams.get('version'), image.content_id)
  return {
    dispose() {},
    async load({ sliceIndex }) {
      if (!storedVolumes.has(image.url)) {
        downloads.push(role)
        if (role === 'pet-mask') {
          preparingLastVolume = true
          await finalVolume
        }
        storedVolumes.add(image.url)
      }
      const length = role === 'mri' ? 4 : role === 'pet' ? 3 : 1
      const pixels = new Float64Array(length).fill(role === 'mapped' ? 45 : ['mri', 'pet'].includes(role) ? sliceIndex + .25 : 1)
      return { pixels, sliceIndex, windowLow: sliceIndex, windowHigh: sliceIndex + 100 }
    },
  }
}
source.value = { examinationId: 12, revision: 'staged' }
const staged = readyMetadata('staged')
staged.overlay_shape = [1, 1, 2]
staged.mri_overlay_offset = [1, 1, 4]
staged.native_pet.mask_shape = [1, 1, 2]
staged.native_pet.mask_offset = [2, 0, 5]
staged.local_volumes = Object.fromEntries(['mri', 'pet', 'mask', 'support', 'mapped', 'pet-mask'].map(role => [role, role + '-content']))
latest(12).resolve(Response.json(staged))
await until(() => preparingLastVolume, 'all six volumes are requested for preparation')
assert.equal(reader.preparingVolumes.value, true)
assert.equal(reader.metadata.value, undefined, 'the viewer waits for the last volume')
assert.equal(reader.frame.value, undefined)
assert.equal(reader.petFrame.value, undefined)
releaseLastVolume()
await until(() => visible().mri?.slice === 5 && visible().pet?.slice === 5, 'display both initial slices after staging')
assert.equal(reader.volumesReady.value, true)
assert.equal(reader.preparingVolumes.value, false)
assert.deepEqual(new Set(downloads), new Set(Object.keys(staged.local_volumes)))
assert.deepEqual(Array.from(reader.frame.value.mask), [0, 0, 0, 1])
assert.equal(reader.frame.value.pet[3], 45)
assert.deepEqual(Array.from(reader.petFrame.value.mask), [0, 0, 1])
reader.setSlice(12)
reader.setPetSlice(14)
await until(() => visible().mri?.slice === 12 && visible().pet?.slice === 14, 'another selected pair reads from staged images')
assert.equal(reader.frame.value.mri[0], 12.25)
assert.equal(reader.petFrame.value.pixels[0], 14.25)
assert.equal(reader.petFrame.value.mask, undefined)

active.value = false
active.value = true
latest(12).resolve(Response.json(staged))
await until(() => visible().mri?.slice === 12 && visible().pet?.slice === 12, 'reopen the same examination with the same cache descriptors')
assert.equal(downloads.length, 6, 'reopening does not fetch any staged volume again')
assert.equal(requests.filter(r => r.exam === 12 && r.slice !== undefined).length, 0, 'staged slicing stays in the browser')

close()
for (const request of requests) request.resolve(new Response(null, { status: 404 }))
console.log('PASS: whole-volume preparation and re-open reuse, on-demand fallback, deferred PET range, and legacy coordinate recovery.')
