// Run from frontend: node scripts/check-reading-presentation.mjs
// Exercises the actual Vue controller functions with synthetic slice responses.
import assert from 'node:assert/strict'
import fs from 'node:fs/promises'
import vm from 'node:vm'
import ts from 'typescript'

const contextCode = await fs.readFile(new URL('../src/utils/reading/readingContext.ts', import.meta.url), 'utf8')
const routing = vm.createContext({ exports: {} })
vm.runInContext(ts.transpileModule(contextCode, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText, routing)
const { usesServerPlanes } = routing.exports

const component = await fs.readFile(new URL('../src/components/reading/CpuSliceViewport.vue', import.meta.url), 'utf8')
const script = component.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1]
const ast = ts.createSourceFile('viewport.ts', script, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS)
const functions = new Set(['loadDisplay', 'scheduleSelection', 'rememberSlice', 'localIndex', 'applyDrafts', 'emitReady', 'setSlice', 'setDisplaySlice', 'scrollSlice'])
const variables = new Set(['selectedLabels', 'editableAvailable', 'editing', 'requestedDisplaySlice'])
const selected = ast.statements.flatMap(node => {
  if (ts.isFunctionDeclaration(node) && functions.has(node.name.text)) return [node.getText(ast)]
  if (ts.isVariableStatement(node)) return node.declarationList.declarations
    .filter(declaration => variables.has(declaration.name.getText(ast)))
    .map(declaration => `const ${declaration.getText(ast)};`)
  return []
}).join('\n')
const code = ts.transpileModule(selected, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
const ref = value => ({ value })
const computed = read => ({ get value() { return read() } })
const tick = async () => { for (let i = 0; i < 8; i++) await Promise.resolve() }

function slice(index, preview = false, frameIndex = 0) {
  const dimensions = preview ? [4, 3, 1] : [8, 6, 1]
  return { dimensions, originalDimensions: [8, 6, 5], spacing: preview ? [2, 2, 1] : [1, 1, 1],
    origin: [0, 0, index], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1], pixels: new Int16Array(dimensions[0] * dimensions[1]),
    labels: new Uint8Array(dimensions[0] * dimensions[1]), min: 0, max: 100, windowLow: 0, windowHigh: 100,
    mode: 'slice', sliceIndex: index, sliceAxis: 2, frameIndex, volumeCount: 2,
    preview: preview ? { strides: [2, 2, 1], originalDimensions: [8, 6, 5], displayDimensions: dimensions, reason: 'preview' } : undefined }
}
function harness(remote = true) {
  const calls = [], events = [], timers = new Map()
  let timerId = 0
  const source = { id: 'synthetic', editable: true, image: remote ? { streamable: true, url: '/api/test.nii' } : { file: {} }, masks: [] }
  const context = vm.createContext({
    AbortController, DOMException, Error, computed, usesServerPlanes,
    props: { source, sliceAxis: 2, tool: 'brush' }, volume: ref(null), busy: ref(false),
    message: ref(''), currentFrame: ref(0), sliceIndex: ref(0), windowCenter: ref(0), windowWidth: ref(1),
    fileState: ref({ revision: ref(0), busy: ref(false) }), generic: ref(false), maskId: ref('legacy'),
    geometry: ref({ title: 'axial' }), controller: null, session: null, generation: 0, sliceTimer: 0,
    loadingSelection: null, requestedSlice: ref(0), reversed: ref(false), requestedFrame: 0, usedDicomDecoder: false,
    sliceCache: new Map(), dwiWindows: new Map(), MAX_SLICE_CACHE_BYTES: 32 * 1024 * 1024,
    lastSourceId: source.id, zoom: 1, pan: [0, 0], loadedFileRevision: 0, rasterDirty: false,
    LEGACY_MASK_ID: 'legacy', draftValues: [],
    nativeToDisplay: (index, count, reversed) => reversed ? count - 1 - index : index,
    displayToNative: (index, count, reversed) => reversed ? count - 1 - index : index,
    pointerCancel() {}, applyExternalEdits() {}, draw() {}, updateCrosshairAxis() {}, requestProbe() {},
    getSliceViewState() {}, ensureReadingCrosshair() { return [4, 3, 2] }, sourceMaskDirty() { return false },
    nextTick: () => Promise.resolve(), emit: (...event) => events.push(event),
    window: { clearTimeout(id) { timers.delete(id) }, setTimeout(callback) { const id = ++timerId; timers.set(id, callback); return id } },
  })
  context.getMaskDraft = () => ({ history: { valuesForPlane: () => context.draftValues } })
  context.session = { readsRemotePlanes: remote, load(options, signal, progress) { return new Promise((resolve, reject) => calls.push({ options, signal, progress, resolve, reject })) } }
  vm.runInContext(code, context)
  return { context, calls, events, timers,
    run: text => vm.runInContext(text, context),
    flushTimer() { const [id, callback] = timers.entries().next().value; timers.delete(id); callback() } }
}

// Load the selected plane once. Neither pixels nor readiness are published
// while the original image and associated mask layers are still loading.
for (const remote of [false, true]) {
  const h = harness(remote), task = h.run('loadDisplay(0, 2, true)')
  assert.equal(h.calls[0].options.previewSlice, undefined)
  assert.equal(h.context.volume.value, null)
  assert.equal(h.context.busy.value, true)
  assert.doesNotMatch(h.context.message.value, /0 MB/)
  h.calls[0].progress({ loaded: 32 * 1024 * 1024 })
  assert.match(h.context.message.value, /32\.0 MB/)
  assert.deepEqual(h.events.at(-1), ['progress', 32 * 1024 * 1024])
  assert.equal(h.events.some(event => event[0] === 'ready'), false)
  assert.equal(h.context.sliceCache.size, 0)
  h.calls[0].resolve(slice(2)); await task
  assert.equal(h.context.volume.value.preview, undefined)
  assert.equal(h.run('editableAvailable.value'), true)
  assert.equal(h.events.filter(event => event[0] === 'ready').length, 1)
  assert.equal(h.context.sliceCache.size, 1)
  await h.run('loadDisplay(0, 2)')
  assert.equal(h.calls.length, 1, 'returning to a decoded slice uses the cache')
}

// Original CT and PET use the staged reader for both entry points.
// Other remote originals keep reading by server plane.
{
  const original = { stage: 'original', editable: false, image: { streamable: true, url: '/api/model-input?v=one' } }
  for (const kind of ['t2w', 'dwi', 'adc', 'other']) assert.ok(usesServerPlanes({ ...original, kind }))
  for (const kind of ['ct', 'pet']) assert.equal(usesServerPlanes({ ...original, kind }), false)
  assert.equal(usesServerPlanes({ ...original, editable: true }), false)
  for (const stage of ['segmentation', 'alignment', 'prediction']) {
    assert.equal(usesServerPlanes({ ...original, stage }), false)
  }
  assert.equal(usesServerPlanes({ ...original, image: { ...original.image, file: {} } }), false)
  assert.equal(usesServerPlanes({ ...original, image: { ...original.image, streamable: false } }), false)
  const h = harness()
  h.context.props.source = { ...h.context.props.source, ...original, kind: 't2w' }
  const task = h.run('loadDisplay(0, 1, true)')
  assert.equal(h.context.message.value, '正在加载所选切片…')
  h.calls[0].resolve(slice(1))
  await task
}

// An initial failure presents no image and never enables editing.
{
  const h = harness(), task = h.run('loadDisplay(0, 1)')
  h.calls[0].reject(new Error('synthetic network failure')); await task
  assert.equal(h.context.volume.value, null)
  assert.equal(h.events.filter(event => event[0] === 'error').length, 1)
  assert.equal(h.run('editableAvailable.value'), false)
  const retry = h.run('loadDisplay(0, 1)')
  h.calls[1].resolve(slice(1)); await retry
  assert.equal(h.context.volume.value.sliceIndex, 1)
}

// Navigation aborts the old request. Even a response that ignores abort
// cannot overwrite the latest frame or install stale mask data.
{
  const h = harness()
  h.context.volume.value = slice(2); h.context.sliceIndex.value = 2
  const previous = h.run('loadDisplay(0, 1)')
  h.context.requestedSlice.value = 4; h.context.requestedFrame = 1
  h.run('scheduleSelection()')
  assert.equal(h.calls[0].signal.aborted, true)
  h.flushTimer(); await tick()
  h.calls[0].progress({ loaded: 32 * 1024 * 1024 })
  assert.equal(h.events.some(event => event[0] === 'progress'), false)
  assert.equal(h.calls[1].options.sliceIndex, 4)
  assert.equal(h.calls[1].options.frameIndex, 1)
  h.calls[0].resolve(slice(1)); await previous
  assert.equal(h.context.volume.value.sliceIndex, 2)
  assert.equal(h.run('editing.value'), false)
  h.calls[1].resolve(slice(4, false, 1)); await tick()
  assert.equal(h.context.volume.value.sliceIndex, 4)
  assert.equal(h.context.volume.value.frameIndex, 1)
  assert.equal(h.context.busy.value, false)
}

// Fast local input must keep presenting planes while skipping queued work.
// Only the latest pending position is read after the current plane finishes.
{
  const h = harness(false)
  h.context.volume.value = slice(0)
  h.run('setSlice(1); setSlice(2); setSlice(3)')
  assert.equal(h.timers.size, 0)
  assert.deepEqual(h.calls.map(call => call.options.sliceIndex), [1])
  assert.equal(h.calls[0].signal.aborted, false)
  h.calls[0].resolve(slice(1)); await tick()
  assert.equal(h.context.volume.value.sliceIndex, 1)
  assert.deepEqual(h.calls.map(call => call.options.sliceIndex), [1, 3])
  h.run('setSlice(4)')
  h.calls[1].resolve(slice(3)); await tick()
  assert.equal(h.context.volume.value.sliceIndex, 3)
  assert.deepEqual(h.calls.map(call => call.options.sliceIndex), [1, 3, 4])
  h.calls[2].resolve(slice(4)); await tick()
  assert.equal(h.context.volume.value.sliceIndex, 4)
  assert.equal(h.context.busy.value, false)
}

// A native range control advances from its requested thumb position while a previous
// frame is decoding. Incoming pixels must never move that thumb backwards.
for (const reversed of [false, true]) {
  const h = harness(), frame = index => ({ ...slice(index), originalDimensions: [8,6,639] })
  h.context.volume.value = frame(319)
  h.context.sliceIndex.value = 319
  h.context.requestedSlice.value = 319
  h.context.reversed.value = reversed
  const start = h.run('requestedDisplaySlice.value')
  for (let step = 1; step <= 20; step++) {
    const thumb = h.run('requestedDisplaySlice.value')
    h.run(`setDisplaySlice(${thumb + 1})`)
    if (h.timers.size) h.flushTimer()
    const current = h.calls.at(-1)
    // Some frames arrive between key events and others remain pending.
    if (step % 3 === 0 || step === 20) {
      current.resolve(frame(current.options.sliceIndex))
      await tick()
    }
    assert.equal(h.run('requestedDisplaySlice.value'), start + step)
  }
  assert.equal(h.context.requestedSlice.value, reversed ? 299 : 339)
  assert.equal(h.context.sliceIndex.value, reversed ? 299 : 339)
}

// A DWI group has its own intensity distribution and keeps the same anatomy.
{
  const h = harness()
  h.context.props.source.kind = 'dwi'
  const start = h.run('loadDisplay(0, 2, true)')
  h.calls[0].resolve(slice(2)); await start
  h.context.windowCenter.value = 72
  h.context.windowWidth.value = 24
  h.context.requestedFrame = 1
  const highB = h.run('loadDisplay(1, 2)')
  h.calls[1].resolve({ ...slice(2, false, 1), windowLow: 3, windowHigh: 15 }); await highB
  assert.equal(h.context.sliceIndex.value, 2)
  assert.equal(h.context.windowCenter.value, 9)
  assert.equal(h.context.windowWidth.value, 12)
  h.context.requestedFrame = 0
  await h.run('loadDisplay(0, 2)')
  assert.equal(h.context.windowCenter.value, 72)
  assert.equal(h.context.windowWidth.value, 24)
}

// Returning to an already displayed native slice cancels a pending request
// without leaving the parent's loading indicator permanently active.
{
  const h = harness()
  h.context.volume.value = slice(1); h.context.sliceIndex.value = 1
  const task = h.run('loadDisplay(0, 3)')
  h.context.requestedSlice.value = 1; h.run('scheduleSelection()')
  assert.equal(h.calls[0].signal.aborted, true)
  assert.equal(h.context.busy.value, false)
  assert.deepEqual(h.events.filter(event => event[0] === 'loading').at(-1), ['loading', false])
  h.calls[0].resolve(slice(3, true)); await task
  assert.equal(h.context.volume.value.sliceIndex, 1)
}

// Draft edits map only to exact sampled voxels in all native axes; unsampled
// voxels must never paint an adjacent voxel in the read-only preview.
for (const axis of [0, 1, 2]) {
  const h = harness(), axes = [0, 1, 2].filter(value => value !== axis)
  h.context.props.sliceAxis = axis
  const shape = [8, 6, 5], display = axes.map(value => Math.ceil(shape[value] / 2)).concat(1)
  const data = { ...slice(1, true), originalDimensions: shape, dimensions: display, sliceAxis: axis,
    labels: new Uint8Array(display[0] * display[1]), preview: { strides: [2, 2, 1] } }
  const point = [0, 0, 0]; point[axis] = 1; point[axes[0]] = 2; point[axes[1]] = 2
  const index = p => p[0] + shape[0] * (p[1] + shape[1] * p[2])
  const unsampled = [...point]; unsampled[axes[0]]++
  h.context.draftValues = [[index(point), 3], [index(unsampled), 2]]
  h.context.data = data; h.run('applyDrafts(data)')
  assert.equal(data.labels[1 + display[0]], 3)
  assert.equal(data.labels.reduce((sum, value) => sum + Number(value !== 0), 0), 1)
}

const mpr = await fs.readFile(new URL('../src/components/reading/SoftwareMprViewport.vue', import.meta.url), 'utf8')
const mprAst = ts.createSourceFile('mpr.ts', mpr.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1], ts.ScriptTarget.Latest, true)
const mprFunctions = new Set(['onReady', 'setFrame', 'onLoading'])
const mprCode = ts.transpileModule(mprAst.statements.filter(node => ts.isFunctionDeclaration(node) && mprFunctions.has(node.name.text))
  .map(node => node.getText(mprAst)).join('\n'), { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText
const events = []
const windows = []
const switches = []
const mprContext = vm.createContext({ presented: ref(false), primary: undefined, syncing: false,
  props: { source: null }, dwiFrame: undefined, dwiPlaneFrames: [],
  planes: [null, { setWindow: (...value) => windows.push(value), setFrame: value => switches.push(value) }, null],
  emit: (...event) => events.push(event), data: { windowCenter: 50, windowWidth: 100 } })
vm.runInContext(mprCode, mprContext)
const mprAction = action => vm.runInContext(action, mprContext)
mprAction('onLoading(true,0);onLoading(true,1);onReady(data,0);onLoading(false,0)')
assert.equal(mprContext.presented.value, true)
assert.deepEqual(events.map(event => event[0]), ['loading', 'ready', 'loading'])
mprAction('onReady(data,1);onLoading(false,1)')
assert.deepEqual(windows, [[50, 100]])
assert.equal(events.length, 3, 'other planes and the surface do not gate primary interaction')
assert.doesNotMatch(mpr, /is-preparing|presentWhenReady/)

mprContext.props.source = { kind: 'dwi' }
mprAction('setFrame(1);onReady({...data,frameIndex:0},1)')
assert.deepEqual(switches, [1, 1], 'late orthogonal pane loads the active DWI group')
assert.deepEqual(windows, [[50, 100]], 'a superseded DWI frame does not inherit the new window')
mprAction('onReady({windowCenter:9,windowWidth:12,frameIndex:1},0);onReady({...data,frameIndex:1},1)')
assert.deepEqual(windows, [[50, 100], [9, 12]])
console.log('PASS: native cache, continuous local scrolling, remote stale response rejection, sampled geometry, and independent MPR/DWI presentation.')
