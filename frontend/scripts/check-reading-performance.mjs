// Run from frontend: node scripts/check-reading-performance.mjs
// Synthetic data only. The OPFS double checks byte-exact indexing, not disk speed.
import assert from 'node:assert/strict'
import { performance } from 'node:perf_hooks'
import vm from 'node:vm'
import { fileURLToPath } from 'node:url'
import { gzipSync } from 'node:zlib'
import { build } from 'esbuild'

const frontend = fileURLToPath(new URL('../', import.meta.url))
async function bundle(path, globalName) {
  const result = await build({ absWorkingDir: frontend, entryPoints: [path], bundle: true, write: false, format: 'iife', globalName, platform: 'browser', target: 'es2022' })
  return result.outputFiles[0].text
}
const [historyCode, workerCode, loaderBundle] = await Promise.all([
  bundle('src/utils/reading/sliceEditHistory.ts', 'historyModule'), bundle('src/utils/reading/nifti.worker.ts'),
  build({ absWorkingDir: frontend, entryPoints: ['src/utils/reading/loadVolume.ts'], external: ['./externalDicom'], bundle: true, write: false, format: 'iife', globalName: 'loaderModule', platform: 'browser', target: 'es2022', logLevel: 'silent' }),
])
const historyContext = vm.createContext({})
vm.runInContext(historyCode, historyContext)
const { SliceEditHistory } = historyContext.historyModule
const dimensions = [128, 128, 100], history = new SliceEditHistory()
for (let z = 0; z < dimensions[2]; z++) {
  for (let i = 0; i < 1000; i++) history.writeGlobal(i + dimensions[0] * dimensions[1] * z, 0, i % 3 + 1)
  history.commit()
}
assert.equal(history.dirty, true)
const planeCoordinate = (index, axis) => axis === 0 ? index % dimensions[0] : axis === 1 ? Math.floor(index / dimensions[0]) % dimensions[1] : Math.floor(index / (dimensions[0] * dimensions[1]))
for (const axis of [0, 1, 2]) for (const slice of [0, 4, dimensions[axis] - 1]) {
  const expected = Array.from(history.valuesForDisplay).filter(([index]) => planeCoordinate(index, axis) === slice)
  assert.deepEqual(Array.from(history.valuesForPlane(dimensions, axis, slice), pair => [...pair]), expected.map(pair => [...pair]))
}
// Indexes must include new edits, undo/redo, and restored/saved baselines.
history.writeGlobal(12000, 0, 1); history.commit()
assert.equal(Array.from(history.valuesForPlane(dimensions, 2, 0)).some(([index]) => index === 12000), true)
history.undo(); assert.equal(new Map(history.valuesForPlane(dimensions, 2, 0)).get(12000), 0)
history.redo(); assert.equal(new Map(history.valuesForPlane(dimensions, 2, 0)).get(12000), 1)
const snapshot = history.snapshot()
history.markSaved(true); assert.equal(history.dirty, false)
history.writeGlobal(12000, 1, 0); history.commit(); assert.equal(history.dirty, true)
history.undo(); assert.equal(history.dirty, false)
history.restore(snapshot); assert.equal(history.dirty, true)
history.markSaved(false); assert.equal(history.dirty, false)
assert.equal(Array.from(history.valuesForPlane(dimensions, 2, 0)).length, 0)

const benchmark = new SliceEditHistory()
for (let z = 0; z < dimensions[2]; z++) for (let i = 0; i < 1000; i++) benchmark.writeGlobal(i + dimensions[0] * dimensions[1] * z, 0, 1)
benchmark.commit()
Array.from(benchmark.valuesForPlane(dimensions, 2, 50)) // Build lazily once.
let checksum = 0
function timed(action, count = 100) { const start = performance.now(); for (let i = 0; i < count; i++) action(); return performance.now() - start }
const oldScanMs = timed(() => { for (const [index, value] of benchmark.valuesForDisplay) if (planeCoordinate(index, 2) === 50) checksum += value })
const planeMs = timed(() => { for (const [, value] of benchmark.valuesForPlane(dimensions, 2, 50)) checksum += value })
assert.equal(checksum, 200000)
console.log(`100,000 edits, 100 axial replays: full scan ${oldScanMs.toFixed(1)} ms; sparse plane ${planeMs.toFixed(1)} ms (1,000 entries per replay)`)

// Exercise the public session cache: sharing image pixels must never share editable
// mask arrays, including when the surface worker transfers ownership of those arrays.
const cachedVolume = {
  dimensions: [2, 2, 1], originalDimensions: [2, 2, 1], spacing: [1, 1, 1], origin: [0, 0, 0], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1],
  mode: 'slice', frameIndex: 0, sliceIndex: 0, sliceAxis: 2, volumeCount: 1, min: 1, max: 4, windowLow: 1, windowHigh: 4,
  pixels: new Int16Array([1, 2, 3, 4]), labels: new Uint8Array([1, 0, 0, 0]), maskLayers: [{ id: 'mask', pixels: new Uint8Array([1, 0, 0, 0]) }],
}
const loaderCalls = []
let terminatedWorkers = 0
class CacheWorker {
  postMessage(message) {
    if (!message.id) return
    loaderCalls.push(message)
    if (message.request.image.url?.endsWith('/pending')) return
    const volume = { ...cachedVolume, sliceIndex: message.options.sliceIndex ?? 0, frameIndex: message.options.frameIndex }
    if (message.options.previewSlice && message.options.sliceIndex === 3) volume.preview = { strides: [2, 2, 1] }
    queueMicrotask(() => {
      const { image, masks } = message.request
      if (image.url?.endsWith('/staging.nii') && !image.streamable) {
        this.onmessage({ data: { cacheKey: image.cacheKey, progress: { loaded: 64, total: 64 } } })
        this.onmessage({ data: { cacheKey: masks[0].cacheKey, progress: { loaded: 32, total: 32 } } })
      }
      this.onmessage({ data: { id: message.id, volume: structuredClone(volume) } })
      this.onmessage({ data: { idle: true } })
    })
  }
  terminate() { terminatedWorkers++ }
}
const loaderContext = vm.createContext({
  window: { location: { origin: 'https://localhost' }, setTimeout, clearTimeout }, navigator: {}, crypto, Worker: CacheWorker, DOMException, DecompressionStream,
  URL: class extends URL { constructor(value, base = 'https://localhost/') { super(value, base) } },
})
vm.runInContext(loaderBundle.outputFiles[0].text, loaderContext)
const session = loaderContext.loaderModule.createReadingSession({ image: { file: new File(['image'], 'image.nii') }, masks: [] })
const first = await session.load({ mode: 'slice' }, new AbortController().signal)
first.labels[0] = 3; first.maskLayers[0].pixels[0] = 0
const second = await session.load({ mode: 'slice' }, new AbortController().signal)
assert.equal(first.pixels, second.pixels)
assert.notEqual(first.labels, second.labels)
assert.equal(second.labels[0], 1); assert.equal(second.maskLayers[0].pixels[0], 1)
structuredClone({ labels: second.labels, layers: second.maskLayers }, { transfer: [second.labels.buffer, second.maskLayers[0].pixels.buffer] })
const third = await session.load({ mode: 'slice' }, new AbortController().signal)
assert.deepEqual(Array.from(third.pixels), [1, 2, 3, 4]); assert.equal(third.labels[0], 1); assert.equal(third.maskLayers[0].pixels[0], 1)
session.dispose()
console.log('PASS: session cache reuses read-only intensities; edits and transferred mask buffers leave cached masks intact.')

{
  const { createReadingSession } = loaderContext.loaderModule
  const source = { image: { url: '/api/isolated' }, masks: [] }
  const reader = createReadingSession(source, { cacheDecoded: false })
  const before = loaderCalls.length
  await reader.load({ mode: 'slice' }, new AbortController().signal)
  await reader.load({ mode: 'slice' }, new AbortController().signal)
  assert.equal(loaderCalls.length, before + 2, 'PSMA owns its frame cache without keeping a duplicate global copy')
  reader.dispose({ finishStaging: false })
  const pending = createReadingSession({ image: { url: '/api/pending' }, masks: [] })
  const result = pending.load({ mode: 'slice' }, new AbortController().signal)
  const rejected = assert.rejects(result, { name: 'AbortError' })
  const previous = terminatedWorkers
  pending.dispose({ finishStaging: false })
  await rejected
  assert.equal(terminatedWorkers, previous + 1, 'leaving PSMA stops an in-flight worker immediately')
}

{
  const signal = new AbortController().signal, { createReadingSession } = loaderContext.loaderModule
  const source = { image: { url: '/api/image', streamable: true, content_id: 'version-one' }, masks: [] }
  const warm = createReadingSession(source)
  const opts = { mode: 'slice', sliceIndex: 2, frameIndex: 1, previewSlice: true }
  await warm.load(opts, signal)
  warm.dispose()
  const read = createReadingSession(source), requests = loaderCalls.length
  const fromCache = await read.load(opts, signal)
  assert.equal(fromCache.sliceIndex, 2)
  assert.equal(fromCache.frameIndex, 1)
  assert.equal(loaderCalls.length, requests, 'reopening a sequence reuses its previously decoded slice')
  await read.load({ ...opts, previewSlice: false }, signal)
  assert.equal(loaderCalls.length, requests, 'native results are shared between preview and exact lookups')
  const sampled = { ...opts, sliceIndex: 3 }
  assert.ok((await read.load(sampled, signal)).preview)
  assert.equal((await read.load({ ...sampled, previewSlice: false }, signal)).preview, undefined)
  assert.equal(loaderCalls.length, requests + 2, 'sampled cache must not satisfy native requests')
  const replacement = createReadingSession({ ...source, image: { ...source.image, content_id: 'version-two' } })
  await replacement.load(opts, signal)
  assert.equal(loaderCalls.length, requests + 3, 'a new version cannot reuse an old cache at the same URL')
  read.dispose(); replacement.dispose()
}

console.log('PASS: cross-session slice reuse, exact geometry and revision isolation.')

{
  const { createReadingSession, createStagedReadingSession } = loaderContext.loaderModule
  const source = { image: { url: '/api/staging.nii', streamable: true }, masks: [{ url: '/api/mask.nii', streamable: true, zone: 'wg' }] }
  const options = { mode: 'slice', sliceIndex: 0 }, signal = new AbortController().signal
  const range = createReadingSession(source)
  await range.load(options, signal); range.dispose()
  assert.equal(loaderCalls.at(-1).request.image.streamable, true)
  loaderContext.navigator.storage = { getDirectory() {} }
  const staged = createStagedReadingSession(source), reported = []
  await staged.load(options, signal, progress => reported.push([progress.loaded, progress.total]))
  assert.equal(loaderCalls.at(-1).request.image.streamable, false, 'a warmed range slice must not bypass complete local staging')
  assert.equal(loaderCalls.at(-1).request.masks[0].streamable, false)
  assert.deepEqual(reported, [[64, undefined], [96, 96]])
  staged.dispose()
}

// The staged reader falls back to server planes when neither browser store is available.
// Reopening a recent slice still reuses it, and a new file version reloads.
{
  const { createStagedReadingSession, setReadingCacheScope } = loaderContext.loaderModule
  setReadingCacheScope('synthetic-login')
  const originalCrypto = loaderContext.crypto, originalStorage = loaderContext.navigator.storage
  loaderContext.navigator.storage = undefined
  loaderContext.crypto = { getRandomValues: originalCrypto.getRandomValues.bind(originalCrypto) }
  // Ordinary LAN HTTP does not expose Web Locks or crypto.randomUUID.
  const source = (id, version) => ({
    image: { url: `/api/examinations/99/imaging/series/${id}/model-input?v=${version}`,
      streamable: true, content_id: id.toString().repeat(64) },
    masks: [],
  })
  const before = loaderCalls.length
  for (const [id, version, sliceIndex] of [[1, 'first', 4], [2, 'first', 6], [1, 'first', 4], [1, 'second', 4]]) {
    const session = createStagedReadingSession(source(id, version))
    const plane = await session.load({ mode: 'slice', sliceIndex }, new AbortController().signal)
    assert.equal(plane.sliceIndex, sliceIndex)
    session.dispose()
  }
  const calls = loaderCalls.slice(before)
  assert.equal(calls.length, 3, 'a return to CT reuses its plane, a changed CT version reloads')
  assert.deepEqual(calls.map(call => new URL(call.request.image.url).searchParams.get('v')), ['first', 'first', 'second'])
  assert.ok(calls.every(call => call.request.image.streamable))
  loaderContext.crypto = originalCrypto
  loaderContext.navigator.storage = originalStorage
  setReadingCacheScope('')
}

// HTTP result viewers must stage the versioned image and all three Mask layers.
{
  const { createStagedReadingSession, setReadingCacheScope } = loaderContext.loaderModule
  loaderContext.navigator.storage = undefined
  loaderContext.indexedDB = { open() { throw new Error('Worker storage is mocked in this routing test') } }
  setReadingCacheScope('alignment-login')
  const image = { url: '/api/analysis-jobs/76/artifacts/pet', content_id: 'a'.repeat(64), streamable: true }
  const masks = ['wg', 'pz', 'tz'].map((zone, index) => ({ zone, streamable: true, content_id: String(index).repeat(64),
    url: `/api/examinations/99/reading/jobs/76/pet/${zone}` }))
  const original = { examination_id: 99, image, masks }
  const revised = { ...original, masks: masks.map(mask => mask.zone === 'wg' ? { ...mask, content_id: 'b'.repeat(64) } : mask) }
  async function open(source, sliceIndex) {
    const session = createStagedReadingSession(source)
    assert.equal(session.readsRemotePlanes, false)
    await session.load({ mode: 'slice', sliceIndex }, new AbortController().signal)
    session.dispose()
    return loaderCalls.at(-1).request
  }
  const first = await open(original, 7), returned = await open(original, 8), edited = await open(revised, 9)
  assert.ok([first.image, ...first.masks].every(file => file.indexedStaging && file.streamable), 'whole staging retains server fallback capability')
  assert.equal(first.image.cacheKey, returned.image.cacheKey)
  assert.equal(first.image.cacheKey, edited.image.cacheKey)
  assert.equal(first.masks[0].cacheKey, returned.masks[0].cacheKey)
  assert.notEqual(first.masks[0].cacheKey, edited.masks[0].cacheKey)
  assert.equal(first.masks[1].cacheKey, edited.masks[1].cacheKey)
  setReadingCacheScope('')
  delete loaderContext.indexedDB
  console.log('PASS: HTTP alignment stages a versioned image with three masks; changing one mask invalidates only that entry.')
}

const missing = () => new DOMException('Not found', 'NotFoundError')
class MemoryFileHandle {
  kind = 'file'; bytes = new Uint8Array()
  constructor(name) { this.name = name }
  async getFile() { return new File([this.bytes], this.name) }
  async createWritable() {
    let output = new Uint8Array()
    return {
      write: async value => { output = typeof value === 'string' ? new TextEncoder().encode(value) : new Uint8Array(value.buffer ?? value, value.byteOffset ?? 0, value.byteLength) },
      close: async () => { this.bytes = output.slice() }, abort: async () => {},
    }
  }
  async createSyncAccessHandle() {
    return {
      truncate: size => { const next = new Uint8Array(size); next.set(this.bytes.subarray(0, size)); this.bytes = next },
      read: (output, { at }) => { const n = Math.min(output.byteLength, this.bytes.byteLength - at); output.set(this.bytes.subarray(at, at + n)); return n },
      write: (input, { at }) => { this.bytes.set(new Uint8Array(input.buffer, input.byteOffset, input.byteLength), at); return input.byteLength },
      flush() {}, close() {},
    }
  }
}
class MemoryDirectory {
  kind = 'directory'; children = new Map()
  async getFileHandle(name, { create } = {}) {
    if (!this.children.has(name)) { if (!create) throw missing(); this.children.set(name, new MemoryFileHandle(name)) }
    return this.children.get(name)
  }
  async getDirectoryHandle(name, { create } = {}) {
    if (!this.children.has(name)) { if (!create) throw missing(); this.children.set(name, new MemoryDirectory()) }
    return this.children.get(name)
  }
  async removeEntry(name) { if (!this.children.delete(name)) throw missing() }
  async *entries() { yield* this.children }
}
class CountedFile extends File {
  bytesRead = 0
  slice(start = 0, end = this.size, type) { const result = super.slice(start, end, type); this.bytesRead += result.size; return result }
}
const specifications = [
  { code: 2, bits: 8, put: 'setUint8' }, { code: 4, bits: 16, put: 'setInt16' },
  { code: 8, bits: 32, put: 'setInt32' }, { code: 16, bits: 32, put: 'setFloat32' },
  { code: 64, bits: 64, put: 'setFloat64' }, { code: 256, bits: 8, put: 'setInt8' },
  { code: 512, bits: 16, put: 'setUint16' }, { code: 768, bits: 32, put: 'setUint32' },
]
function makeNifti(specification, little = true, shape = [5, 7, 9], frames = 2, slope = 1, intercept = 0, mask = false) {
  const { code, bits, put } = specification, voxelBytes = bits / 8
  const buffer = new ArrayBuffer(352 + shape.reduce((a, b) => a * b, frames) * voxelBytes), view = new DataView(buffer)
  view.setInt32(0, 348, little); view.setInt16(40, frames > 1 ? 4 : 3, little)
  for (let axis = 0; axis < 3; axis++) { view.setInt16(42 + axis * 2, shape[axis], little); view.setFloat32(80 + axis * 4, [1.25, 2.5, 3.75][axis], little) }
  view.setInt16(48, frames, little); view.setInt16(70, code, little); view.setInt16(72, bits, little)
  view.setFloat32(108, 352, little); view.setFloat32(112, slope, little); view.setFloat32(116, intercept, little)
  view.setUint8(123, 2); view.setInt16(254, 1, little)
  for (let row = 0; row < 3; row++) { view.setFloat32(280 + (row * 4 + row) * 4, [1.25, 2.5, 3.75][row], little); view.setFloat32(280 + (row * 4 + 3) * 4, [10, 20, 30][row], little) }
  new Uint8Array(buffer, 344, 4).set([110, 43, 49, 0])
  const at = (x, y, z, frame) => mask ? Number((x + y + z) % 3 === 0) : ((x + 10 * y + 100 * z + 1000 * frame) % 101) - (code === 256 || code === 4 || code === 8 || code === 16 || code === 64 ? 50 : 0)
  for (let frame = 0; frame < frames; frame++) for (let z = 0; z < shape[2]; z++) for (let y = 0; y < shape[1]; y++) for (let x = 0; x < shape[0]; x++) {
    const index = x + shape[0] * (y + shape[1] * (z + shape[2] * frame))
    view[put](352 + index * voxelBytes, at(x, y, z, frame), little)
  }
  return { file: new CountedFile([buffer], 'synthetic.nii'), shape, at: (x, y, z, frame) => Math.fround(at(x, y, z, frame) * (slope || 1) + (slope ? intercept : 0)) }
}
let sequence = 0, active
const storage = {}, context = vm.createContext({
  File, Blob, DOMException, AbortController, TextEncoder, TextDecoder, URL, crypto, setTimeout, clearTimeout, console, ReadableStream, DecompressionStream,
  navigator: { storage, locks: { request: async (_name, _options, action) => action() } },
  self: { postMessage: message => { if (message.id !== active?.id) return; if (message.error) active.reject(new Error(message.error)); else if (message.volume) active.resolve(message.volume) } },
})
vm.runInContext(workerCode, context)
async function decode(image, axis, slice, frame, masks = []) {
  const id = ++sequence
  return new Promise((resolve, reject) => {
    active = { id, resolve, reject }
    context.self.onmessage({ data: { id, request: { image: { file: image.file, cacheKey: image.key ??= `test-${id}` }, masks }, options: { mode: 'slice', sliceAxis: axis, sliceIndex: slice, frameIndex: frame, maxPixelBytes: 16 * 1024 * 1024 } } })
  })
}
  // A whole-body PET header with 639 planes must still read only requested planes.
  // Generate pixels on demand so the fixture itself never allocates a whole study.
  {
    const shape = [512, 512, 639], planeBytes = shape[0] * shape[1] * 4
    const header = await makeNifti(specifications[2], true, [1, 1, 1], 1, 1.5, -7).file.slice(0, 352).arrayBuffer()
    const headerView = new DataView(header)
    shape.forEach((value, axis) => headerView.setInt16(42 + axis * 2, value, true))
    let pixelReads = 0
    const file = { size: 352 + planeBytes * shape[2], slice(start, end) {
      return { async arrayBuffer() {
        const buffer = new ArrayBuffer(end - start)
        if (start < 352) {
          new Uint8Array(buffer).set(new Uint8Array(header, start, Math.min(end, 352) - start))
        } else {
          pixelReads += end - start
          new Int32Array(buffer).fill(19)
        }
        return buffer
      } }
    } }
    const started = performance.now()
    for (let slice = 500; slice < 520; slice++) {
      const result = await decode({ file }, 2, slice, 0)
      assert.equal(result.pixels.length, 512 * 512)
      assert.equal(result.pixels[0], 21.5)
      assert.equal(result.pixels.at(-1), 21.5)
    }
    assert.equal(pixelReads, 20 * planeBytes)
    console.log(`PASS: scaled 512x512x639 PET, 20 native planes decode in ${(performance.now()-started).toFixed(1)} ms; reads exactly 20 MiB with no whole-study allocation.`)
  }
  let verified = 0
for (const indexed of [false, true]) {
  const root = new MemoryDirectory()
  storage.getDirectory = indexed ? async () => root : undefined
  for (const spec of specifications) for (const little of [true, false]) for (const scaling of [[1, 0], [1.5, -7], [0, 99]]) {
    const image = makeNifti(spec, little, [5, 7, 9], 2, ...scaling)
    for (const axis of [0, 1, 2]) for (const frame of [0, 1]) {
      const slice = 2, result = await decode(image, axis, slice, frame), axes = [0, 1, 2].filter(a => a !== axis)
      assert.deepEqual(Array.from(result.dimensions), [image.shape[axes[0]], image.shape[axes[1]], 1])
      assert.deepEqual(Array.from(result.spacing), axes.concat(axis).map(a => [1.25, 2.5, 3.75][a]))
      const origin = [-10, -20, 30]; origin[axis] += (axis === 2 ? 1 : -1) * [1.25, 2.5, 3.75][axis] * slice
      assert.deepEqual(Array.from(result.origin), origin)
      assert.equal(result.spatialVerified, true); assert.equal(result.frameIndex, frame); assert.equal(result.volumeCount, 2)
      const expected = []
      for (let y = 0; y < image.shape[axes[1]]; y++) for (let x = 0; x < image.shape[axes[0]]; x++) { const point = []; point[axis] = slice; point[axes[0]] = x; point[axes[1]] = y; expected.push(image.at(...point, frame)) }
      assert.deepEqual(Array.from(result.pixels), expected, `${indexed ? 'indexed' : 'fallback'} dtype=${spec.code} little=${little} scale=${scaling} axis=${axis} frame=${frame}`)
      verified++
    }
  }
}
storage.getDirectory = undefined
for (const spec of specifications) for (const little of [true, false]) for (const scaling of [[1, 0], [1.5, -7]]) {
  const selection = makeNifti(spec, little, [32, 32, 17], 1, ...scaling)
  await decode(selection, 2, 8, 0)
  assert.equal(selection.file.bytesRead, 32 * 32 * spec.bits / 8 + 546, `Axial I/O must stop at the slice boundary (dtype ${spec.code}, little ${little}, scale ${scaling})`)
}
const image = makeNifti(specifications[1], true, [256, 256, 128], 1)
await decode(image, 2, 64, 0)
const planeBytes = 256 * 256 * 2
assert.equal(image.file.bytesRead, planeBytes + 546)
console.log(`Axial first read: ${image.file.bytesRead.toLocaleString()} bytes incl. header; previous full-frame path read ${(256 * 256 * 128 * 2 + 546).toLocaleString()} bytes before the same slice (128x pixel I/O reduction)`)

const maskImage = makeNifti(specifications[1], true, [5, 7, 9], 1)
const mask = makeNifti(specifications[0], true, [5, 7, 9], 1, 1, 0, true)
const masked = await decode(maskImage, 2, 2, 0, [{ file: mask.file, cacheKey: 'mask', zone: 'wg' }])
assert.equal(masked.labels.length, 35)
for (let y = 0; y < 7; y++) for (let x = 0; x < 5; x++) assert.equal(masked.labels[x + 5 * y], mask.at(x, y, 2, 0))
console.log(`PASS: ${verified} slice decodes (8 dtypes, both endians, scaling/disabled scaling, 3 axes, 4D frames, OPFS bricks and fallback); geometry, mask overlay and edit history verified.`)

// The remote transport must transfer only headers and requested planes, including masks.
context.location = { origin: 'https://localhost' }
const remoteFiles = new Map(), requests = []
context.fetch = async target => {
  const url = new URL(target), file = remoteFiles.get(url.pathname), mode = url.searchParams.get('reading')
  assert.ok(file, 'Only explicitly registered authenticated image URLs are fetched')
  if (mode === null && file.gzip) {
    requests.push({ mode: 'download', bytes: file.gzip.byteLength })
    return new Response(file.gzip, { headers: { 'Content-Length': String(file.gzip.byteLength) } })
  }
  const raw = file.bytes, view = new DataView(raw), little = view.getInt32(0,true) === 348
  let payload
  if(mode === 'header') payload = raw.slice(0,544)
  else {
    assert.equal(url.searchParams.get('revision'), 'test-version')
    assert.ok(mode === 'plane' || mode === 'volume', 'Reading must never fetch a complete file or volume range')
    const axis=Number(url.searchParams.get('axis')), index=Number(url.searchParams.get('index')), frame=Number(url.searchParams.get('frame'))
    const shape=[0,1,2].map(a=>view.getInt16(42+2*a,little)), axes=[0,1,2].filter(a=>a!==axis), bytes=view.getInt16(72,little)/8
    if(mode === 'volume') {
      const steps=[0,1,2].map(a=>Number(url.searchParams.get(`step${a}`)))
      const dimensions=shape.map((size,a)=>Math.ceil(size/steps[a]))
      payload=new ArrayBuffer(dimensions.reduce((a,b)=>a*b,1)*bytes)
      const output=new Uint8Array(payload),input=new Uint8Array(raw)
      for(let z=0;z<dimensions[2];z++)for(let y=0;y<dimensions[1];y++)for(let x=0;x<dimensions[0];x++){
        const start=352+(x*steps[0]+shape[0]*(y*steps[1]+shape[1]*(z*steps[2]+shape[2]*frame)))*bytes
        output.set(input.subarray(start,start+bytes),(x+dimensions[0]*(y+dimensions[1]*z))*bytes)
      }
    } else {
    const steps=axes.map(a=>Number(url.searchParams.get(`step${a}`)||1)),dimensions=axes.map((a,i)=>Math.ceil(shape[a]/steps[i]))
    payload=new ArrayBuffer(dimensions[0]*dimensions[1]*bytes)
    const output=new Uint8Array(payload),input=new Uint8Array(raw)
    for(let y=0;y<dimensions[1];y++)for(let x=0;x<dimensions[0];x++){
      const ijk=[];ijk[axis]=index;ijk[axes[0]]=x*steps[0];ijk[axes[1]]=y*steps[1]
      const start=352+(ijk[0]+shape[0]*(ijk[1]+shape[1]*(ijk[2]+shape[2]*frame)))*bytes
      output.set(input.subarray(start,start+bytes),(x+dimensions[0]*y)*bytes)
    }
    }
  }
  requests.push({mode,bytes:payload.byteLength})
  return new Response(payload,{headers:{'X-Nifti-Size':String(raw.byteLength),'X-Nifti-Revision':'test-version'}})
}
async function remoteDescriptor(image,name){
  const url='/api/test/'+name
  remoteFiles.set(url,{bytes:await image.file.arrayBuffer()})
  return {url,streamable:true,cacheKey:name}
}
async function remoteDecode(image,axis,slice,frame,masks=[]){
  const id=++sequence
  return new Promise((resolve,reject)=>{active={id,resolve,reject};context.self.onmessage({data:{id,request:{image,masks},options:{mode:'slice',sliceAxis:axis,sliceIndex:slice,frameIndex:frame}}})})
}

// Complete gzip and mask downloads are staged once. Revisiting any plane never
// requests slice data from the server again, even if that plane was not decoded.
{
  const root = new MemoryDirectory()
  storage.getDirectory = async () => root
  const fixture = makeNifti(specifications[1], true, [7, 9, 11], 1)
  const layer = makeNifti(specifications[0], true, [7, 9, 11], 1, 1, 0, true)
  const source = { ...await remoteDescriptor(fixture, 'local-image.nii.gz'), streamable: false }
  const overlay = { ...await remoteDescriptor(layer, 'local-mask.nii.gz'), streamable: false, zone: 'wg' }
  for (const descriptor of [source, overlay]) {
    const file = remoteFiles.get(descriptor.url)
    file.gzip = gzipSync(new Uint8Array(file.bytes))
  }
  const before = requests.length
  const firstPlane = await remoteDecode(source, 2, 0, 0, [overlay])
  assert.deepEqual(requests.slice(before).map(item => item.mode), ['download', 'download'])
  const axialEnd = await remoteDecode(source, 2, 10, 0, [overlay])
  const sagittal = await remoteDecode(source, 0, 4, 0, [overlay])
  assert.equal(firstPlane.pixels[0], fixture.at(0, 0, 0, 0))
  assert.equal(axialEnd.pixels[12], fixture.at(5, 1, 10, 0))
  assert.equal(sagittal.labels[10], layer.at(4, 1, 1, 0))
  assert.equal(requests.length, before + 2, 'after complete staging, new native planes only read browser-local data')
  storage.getDirectory = undefined
}
console.log('PASS: full gzip image and mask staging reports aggregate MB and subsequent native slices use no HTTP.')

// Run a fresh real worker for every reader so a repeat read can only come from
// the shared staged file, not a worker's previous image or its decoded slice.
{
  const root = new MemoryDirectory()
  const navigator = { storage: { getDirectory: async () => root },
    locks: { request: async (_name, _options, action) => action({}) } }
  const inputs = []
  class StagedWorker {
    constructor() {
      this.sandbox = vm.createContext({
        File, Blob, DOMException, AbortController, TextEncoder, TextDecoder, URL, crypto,
        setTimeout, clearTimeout, console, ReadableStream, DecompressionStream, navigator,
        location: context.location, fetch: context.fetch,
        self: { postMessage: data => queueMicrotask(() => { if (!this.stopped) this.onmessage({ data }) }) },
      })
      vm.runInContext(workerCode, this.sandbox)
    }
    postMessage(data) {
      if (data.request) inputs.push(data.request.image)
      this.sandbox.self.onmessage({ data })
    }
    terminate() { this.stopped = true }
  }
  const viewers = vm.createContext({
    window: { location: context.location, setTimeout, clearTimeout }, navigator, crypto, Worker: StagedWorker,
    DOMException, DecompressionStream, TextEncoder, TextDecoder,
    URL: class extends URL { constructor(value, base = 'https://localhost/') { super(value, base) } },
  })
  vm.runInContext(loaderBundle.outputFiles[0].text, viewers)
  const { createStagedReadingSession, setReadingCacheScope } = viewers.loaderModule
  setReadingCacheScope('synthetic-login')
  function makeSource(id, version) {
    return { image: {
      url: '/api/examinations/99/imaging/series/' + id + '/model-input?v=' + version,
      content_id: String(id).repeat(64), streamable: true,
    }, masks: [] }
  }
  const ct = makeSource(1, 'first'), pet = makeSource(2, 'first'), editedCt = makeSource(1, 'second')
  const fixtures = [makeNifti(specifications[1], true, [7,9,11], 1),
    makeNifti(specifications[4], true, [7,9,11], 1, 2, 30)]
  for (const [source, fixture] of [[ct, fixtures[0]], [pet, fixtures[1]]]) {
    const bytes = await fixture.file.arrayBuffer()
    remoteFiles.set(new URL(source.image.url, context.location.origin).pathname,
      { bytes, gzip: gzipSync(new Uint8Array(bytes)) })
  }

  const before = requests.length
  // Preview CT, switch to PET, then return to a different CT slice in a
  // separate workstation session. Different slice indices bypass the memory LRU.
  for (const [source, fixture, sliceIndex, expectsDownload] of [
    [ct, fixtures[0], 1, true],
    [pet, fixtures[1], 2, true],
    [{ ...ct, image: { ...ct.image } }, fixtures[0], 8, false],
  ]) {
    const session = createStagedReadingSession(source)
    const progress = []
    const plane = await session.load({ mode: 'slice', sliceAxis: 2, sliceIndex },
      new AbortController().signal, event => progress.push(event))
    assert.equal(plane.pixels[1], fixture.at(1, 0, sliceIndex, 0))
    assert.equal(progress.length > 0, expectsDownload, 'staged cache hits do not report download progress')
    session.dispose()
    await Promise.resolve()
  }
  assert.deepEqual(requests.slice(before).map(({ mode }) => mode), ['download', 'download'])
  assert.equal(inputs.length, 3, 'the reopened CT uses a new worker to read a slice')
  assert.equal(inputs[0].cacheKey, inputs[2].cacheKey, 'preview and workstation use the same staged CT file')
  assert.notEqual(inputs[0].cacheKey, inputs[1].cacheKey)
  assert.ok(inputs.every(({ streamable }) => !streamable))

  const replacement = createStagedReadingSession(editedCt)
  await replacement.load({ mode: 'slice', sliceAxis: 2, sliceIndex: 8 }, new AbortController().signal)
  replacement.dispose()
  assert.notEqual(inputs[0].cacheKey, inputs.at(-1).cacheKey)
  assert.deepEqual(requests.slice(before).map(({ mode }) => mode), ['download', 'download', 'download'])
  console.log('PASS: CT -> PET -> CT uses one complete download per version and shares the staged volume across viewers.')
}

let remoteChecks=0
for(const spec of specifications)for(const little of [true,false]){
  const fixture=makeNifti(spec,little,[5,7,9],2,1.5,-7), descriptor=await remoteDescriptor(fixture,'remote-'+remoteChecks)
  const maskFixture=makeNifti(specifications[0],little,[5,7,9],1,1,0,true)
  const maskDescriptor={...await remoteDescriptor(maskFixture,'mask-'+remoteChecks),zone:'wg'}
  for(const axis of [0,1,2])for(const frame of [0,1]){
    const result=await remoteDecode(descriptor,axis,2,frame,[maskDescriptor]),axes=[0,1,2].filter(a=>a!==axis)
    for(let y=0;y<fixture.shape[axes[1]];y++)for(let x=0;x<fixture.shape[axes[0]];x++){
      const point=[];point[axis]=2;point[axes[0]]=x;point[axes[1]]=y
      assert.equal(result.pixels[x+fixture.shape[axes[0]]*y],fixture.at(...point,frame))
      assert.equal(result.labels[x+fixture.shape[axes[0]]*y],maskFixture.at(...point,0))
    }
    const expectedOrigin=[-10,-20,30];expectedOrigin[axis]+=(axis===2?1:-1)*[1.25,2.5,3.75][axis]*2
    assert.deepEqual(Array.from(result.origin),expectedOrigin)
    remoteChecks++
  }
}
const precise=makeNifti(specifications.find(s=>s.code===64),true,[5,7,9],1)
const preciseBytes=await precise.file.arrayBuffer();new DataView(preciseBytes).setFloat64(352,16777217.12345679,true)
precise.file=new File([preciseBytes],'precision.nii')
const preciseResult=await remoteDecode(await remoteDescriptor(precise,'precision'),2,0,0)
assert.equal(preciseResult.pixels[0],16777217.12345679,'Float64 values must not be truncated to float32')
const shiftedMaskBytes=await mask.file.arrayBuffer();new DataView(shiftedMaskBytes).setFloat32(292,999,true)
const shiftedMask=await remoteDescriptor({file:new File([shiftedMaskBytes],'shifted.nii')},'shifted')
await assert.rejects(remoteDecode(await remoteDescriptor(maskImage,'aligned-image'),2,2,0,[{...shiftedMask,zone:'wg'}]),/空间坐标不一致/)
const bandwidthFixture=makeNifti(specifications[1],true,[256,256,128],1)
const before=requests.length
await remoteDecode(await remoteDescriptor(bandwidthFixture,'bandwidth'),2,64,0)
const transmitted=requests.slice(before).reduce((sum,item)=>sum+item.bytes,0)
assert.equal(transmitted,544+256*256*2)
console.log(`PASS: ${remoteChecks} remote image + mask decodes; 3 axes, 4D, both endians, scaling, float64 precision, mismatched mask rejection. First 256x256 slice transfers ${transmitted} bytes instead of ${352+256*256*128*2} bytes (raw comparison).`)

const tiny=makeNifti(specifications[0],true,[2,2,2],1)
const tinyResult=await remoteDecode(await remoteDescriptor(tiny,'tiny'),2,1,0)
assert.deepEqual(Array.from(tinyResult.pixels),[tiny.at(0,0,1,0),tiny.at(1,0,1,0),tiny.at(0,1,1,0),tiny.at(1,1,1,0)])
console.log('PASS: sub-544-byte NIfTI header and plane loading.')

// Revisited slices use the version-bound cache and return non-detached buffers.
const cachedDescriptor=await remoteDescriptor(bandwidthFixture,'cache-check')
const once=await remoteDecode(cachedDescriptor,2,60,0), requestCount=requests.length
once.pixels.fill(0)
const twice=await remoteDecode(cachedDescriptor,2,60,0)
assert.equal(requests.length,requestCount)
assert.equal(twice.pixels[1],bandwidthFixture.at(1,0,60,0))
let previewChecks=0
for(const spec of specifications)for(const little of [true,false]) {
  const fixture=makeNifti(spec,little,[31,29,23],2,1.5,-7)
  const image=await remoteDescriptor(fixture,`preview-${spec.code}-${little}`),id=++sequence
  const before=requests.length
  const result=await new Promise((resolve,reject)=>{active={id,resolve,reject};context.self.onmessage({data:{id,request:{image,masks:[]},options:{mode:'volume',frameIndex:1,maxPixelBytes:4096,maxTextureDimension:16}}})})
  const steps=result.preview.strides,expected=[]
  for(let z=0;z<fixture.shape[2];z+=steps[2])for(let y=0;y<fixture.shape[1];y+=steps[1])for(let x=0;x<fixture.shape[0];x+=steps[0])expected.push(fixture.at(x,y,z,1))
  assert.deepEqual(Array.from(result.pixels),expected)
  assert.deepEqual(requests.slice(before).map(item=>item.mode),['header','volume'])
  assert.ok(requests.at(-1).bytes < 4096)
  previewChecks++
}
console.log(`PASS: revisited slice uses zero network requests; ${previewChecks} sampled remote volumes preserve exact voxels, endian, scaling and 4D frame without full-volume transfers.`)

let previewPlanes = 0
for (const spec of specifications) for (const little of [true, false]) {
  const fixture = makeNifti(spec, little, [513,17,9], 2, 1.5, -7)
  const image = await remoteDescriptor(fixture, `preview-plane-${spec.code}-${little}`)
  for (const axis of [0,1,2]) {
    const id=++sequence,index=3,before=requests.length
    const result=await new Promise((resolve,reject)=>{active={id,resolve,reject};context.self.onmessage({data:{id,request:{image,masks:[]},options:{mode:'slice',previewSlice:true,sliceAxis:axis,sliceIndex:index,frameIndex:1}}})})
    const axes=[0,1,2].filter(a=>a!==axis),strides=result.preview?.strides??[1,1,1],expected=[]
    for(let y=0;y<fixture.shape[axes[1]];y+=strides[1])for(let x=0;x<fixture.shape[axes[0]];x+=strides[0]){
      const p=[];p[axis]=index;p[axes[0]]=x;p[axes[1]]=y;expected.push(fixture.at(...p,1))
    }
    assert.deepEqual(Array.from(result.pixels),expected)
    assert.ok(result.dimensions[0]<=256&&result.dimensions[1]<=256)
    assert.ok(requests.slice(before).every(item=>['header','plane'].includes(item.mode)))
    const native=await remoteDecode(image,axis,index,1)
    assert.equal(native.preview,undefined)
    assert.equal(native.pixels.length,fixture.shape[axes[0]]*fixture.shape[axes[1]])
    previewPlanes++
  }
}
console.log(`PASS: ${previewPlanes} progressive preview planes match native sampled voxels; full-resolution follow-up is not contaminated by preview cache.`)

// A failed parallel mask batch must finish its delayed sibling before the worker
// starts the next job. This double deliberately ignores AbortSignal for one read,
// as local file I/O can do, to expose cross-request controller contamination.
{
  const firstImage = await remoteDescriptor(makeNifti(specifications[1], true, [5,7,9], 1), 'batch-first-image')
  const nextImage = await remoteDescriptor(makeNifti(specifications[1], true, [5,7,9], 1), 'batch-next-image')
  const failMask = { ...await remoteDescriptor(makeNifti(specifications[0], true, [5,7,9], 1, 1, 0, true), 'batch-fail-mask'), zone: 'wg' }
  const delayedMask = { ...await remoteDescriptor(makeNifti(specifications[0], true, [5,7,9], 1, 1, 0, true), 'batch-delayed-mask'), zone: 'pz' }
  const deferred = () => { let resolve; const promise = new Promise(done => { resolve = done }); return { promise, resolve } }
  const delayedStarted = deferred(), releaseDelayed = deferred(), batchAborted = deferred()
  const replies = [], pending = new Map(), signals = []
  let nextReads = 0
  const isolated = vm.createContext({
    File, Blob, DOMException, AbortController, TextEncoder, TextDecoder, URL, crypto, setTimeout, clearTimeout,
    location: context.location, navigator: { storage: {} },
    self: { postMessage(message) {
      if (message.id === undefined) return
      replies.push(message)
      pending.get(message.id)?.(message)
    } },
    fetch: async (target, options) => {
      const url = new URL(target), header = url.searchParams.get('reading') === 'header'
      if (url.pathname === delayedMask.url && header) {
        signals.push(options.signal)
        options.signal.addEventListener('abort', () => batchAborted.resolve(), { once: true })
        delayedStarted.resolve()
        await releaseDelayed.promise
      }
      if (url.pathname === failMask.url && header) {
        await delayedStarted.promise
        return new Response('synthetic failure', { status: 503 })
      }
      if (url.pathname === nextImage.url) { nextReads++; signals.push(options.signal); assert.equal(options.signal.aborted, false) }
      return context.fetch(target, options)
    },
  })
  vm.runInContext(workerCode, isolated)
  const submit = (id, image, masks) => {
    const done = new Promise(resolve => pending.set(id, resolve))
    isolated.self.onmessage({ data: { id, request: { image, masks }, options: { mode: 'slice', sliceAxis: 2, sliceIndex: 2, frameIndex: 0 } } })
    return done
  }
  let timeout
  try {
    const first = submit(10001, firstImage, [failMask, delayedMask])
    await delayedStarted.promise
    const next = submit(10002, nextImage, [])
    await Promise.race([batchAborted.promise, new Promise((_, reject) => { timeout = setTimeout(() => reject(new Error('Failed batch did not abort its sibling')), 5000) })])
    clearTimeout(timeout)
    for (let i = 0; i < 8; i++) await Promise.resolve()
    assert.equal(replies.length, 0, 'failed batch must wait for the still-pending sibling')
    assert.equal(nextReads, 0, 'next job must not share its controller with the failed batch')
    releaseDelayed.resolve()
    const [failure, success] = await Promise.all([first, next])
    assert.match(failure.error, /503/, 'retain the original error instead of hiding it as cancellation')
    assert.equal(success.error, undefined)
    assert.ok(success.volume)
    assert.equal(success.volume.pixels.length, 35)
    assert.equal(signals[0].aborted, true)
    assert.ok(signals.slice(1).every(signal => signal !== signals[0] && !signal.aborted))
    console.log('PASS: failed mask batch settles all siblings, retains the original error, and leaves the next queued request un-aborted.')
  } finally { clearTimeout(timeout); releaseDelayed.resolve() }
}
