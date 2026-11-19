// Exercise the actual panel's reactive state without a browser or patient data.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import { transform } from 'esbuild'
import { reactive, ref, computed, watch, nextTick } from 'vue'

const source = await readFile(new URL('../src/components/PsmaHotspotsPanel.vue', import.meta.url), 'utf8')
const setup = source.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm, '')
const access = `globalThis.panel = {result,source,readerOpen,ready,canGenerate,
  targetsReady,targetsRunning,targetsBusy,targetsError,load,generate,requestTargets,openReader,retryReader}`
const code = (await transform(`${setup}\n${access}`, { loader: 'ts', target: 'es2022' })).code
const target = { id: 'T01', slice: 2, mri_index: [10, 20, 2], target_lps_mm: [12, 24, 6], pet_lps_mm: [5, 6, 7], peak_value: 900, volume_mm3: 25, included: true }
const initial = () => ({ status: 'succeeded', display_mode: 'heatmap', revision: 'heatmap-a', alignment_job_id: 7,
  source_job_id: 7, can_generate: true, notice: '', candidates: [], slices: 12, default_slice: 1,
  heatmap_range: [0, 1000], targets_status: 'ready', targets_revision: 'targets-a', targets: [target] })
const settle = async () => { for (let i = 0; i < 5; i++) { await Promise.resolve(); await nextTick() } }
function harness(value = initial(), targetRequest) {
  let server = structuredClone(value), nextTimer = 0, dispose
  const timers = new Map(), calls = { get: 0, generate: [], targets: [], confirm: [], retry: 0 }
  const props = reactive({ examinationId: 1, alignmentJob: { id: 7, result: { review_status: 'confirmed' } } })
  const readonly = ref(false)
  const region = { metadata: ref(), frame: ref(), requestedSlice: ref(), busy: ref(false), error: ref(''), errorStatus: ref() }
  const context = vm.createContext({ ref, computed, watch,
    useRoute: () => ({ query: {}, path: '/patients/1/examinations/1/analysis', fullPath: '/patients/1/examinations/1/analysis' }),
    defineProps: () => props, onBeforeUnmount: callback => { dispose = callback },
    recordEditingState: { readonly }, notifyStatisticsUpdated() {},
    setTimeout: (callback, delay) => { const id = ++nextTimer; timers.set(id, { callback, delay }); return id },
    clearTimeout: id => timers.delete(id),
    usePsmaRegion: (source, active) => {
      region.source = source; region.active = active
      return { ...region, setSlice: value => { region.requestedSlice.value = value }, retry: () => { calls.retry++ } }
    },
    hotspotsApi: {
      get: async () => { calls.get++; return structuredClone(server) },
      generate: async (...args) => { calls.generate.push(args); return structuredClone(server) },
      targets: async (...args) => {
        calls.targets.push(args)
        if (targetRequest) return await targetRequest(...args)
        server = { ...server, targets_status: 'pending', targets_revision: 'new-targets' }
        return structuredClone(server)
      },
      confirm: async (...args) => {
        calls.confirm.push(args)
        server = { ...server, confirmed_at: '2026-11-18T00:00:00Z', review_revision: 'reviewed' }
        return structuredClone(server)
      },
    },
  })
  vm.runInContext(code, context)
  return { panel: context.panel, props, readonly, region, calls, timers,
    setServer: value => { server = structuredClone(value) }, dispose: () => dispose(),
    async poll() {
      const entry = [...timers].find(([, value]) => value.delay === 1500)
      assert.ok(entry, 'expected target polling to remain active')
      timers.delete(entry[0]); await entry[1].callback(); await settle()
    },
  }
}

// A workflow response replaces its job object every refresh. This must not
// reload or reset an already generated heatmap with the same source identity.
{
  const h = harness(); await settle()
  assert.equal(h.panel.ready.value, true); assert.equal(h.calls.get, 1)
  assert.equal(h.region.active(), false, 'the analysis card does not load image data')
  h.panel.openReader(); assert.equal(h.region.active(), true)
  const originalSource = h.region.source()
  h.props.alignmentJob = { id: 7, result: { review_status: 'confirmed' } }
  await settle()
  assert.equal(h.calls.get, 1); assert.equal(h.region.active(), true)
  await h.panel.load(); await settle()
  assert.equal(h.region.source(), originalSource)
  await h.panel.generate(); await h.panel.generate(true)
  assert.equal(h.calls.generate[0][2], false); assert.equal(h.calls.generate[1][2], true)
  h.dispose()
}

// Upgrade positions from an existing heatmap once; never regenerate its pixels.
{
  const old = { ...initial(), targets: undefined, targets_status: 'pending', targets_revision: undefined }
  const h = harness(old); await settle()
  assert.equal(h.calls.targets.length, 1); assert.equal(h.calls.generate.length, 0)
  assert.equal(h.panel.targetsRunning.value, true)
  h.panel.openReader()
  const queuedSource = h.region.source()
  h.setServer({ ...old, targets_status: 'ready', targets_revision: 'new-targets', targets: [target] })
  await h.poll()
  assert.equal(h.panel.targetsReady.value, true); assert.equal(h.calls.targets.length, 1)
  assert.equal(h.region.source(), queuedSource, 'target updates never invalidate image data')
  assert.equal(h.region.active(), true)
  await h.panel.load(); await settle(); assert.equal(h.calls.targets.length, 1)
  h.dispose()
}

// Doctors can read saved maps without changing the record or confirming the alignment overlay.
{
  const h = harness({ ...initial(), can_generate: false }); await settle(); h.panel.openReader()
  assert.equal(h.region.active(), true)
  assert.equal(h.panel.canGenerate.value, false)
  assert.equal(h.calls.confirm.length, 0)
  h.dispose()
}

// An invalidated server revision closes the old viewer; a network retry reuses its source.
{
  const h = harness(); await settle(); h.panel.openReader()
  h.region.errorStatus.value = 0
  await h.panel.retryReader(); assert.equal(h.calls.get, 1); assert.equal(h.calls.retry, 1)
  h.region.errorStatus.value = 409
  h.setServer({ ...initial(), status: 'stale' })
  await h.panel.retryReader()
  assert.equal(h.calls.get, 2); assert.equal(h.calls.retry, 1); assert.equal(h.region.active(), false)
  h.dispose()
}

// A transient failure does not repeatedly enqueue work on every status refresh.
{
  let failure = true
  const old = { ...initial(), targets: undefined, targets_status: 'pending', targets_revision: undefined }
  const h = harness(old, async () => {
    if (failure) throw new Error('temporary failure')
    return { ...old, targets_status: 'ready', targets: [target], targets_revision: 'retry' }
  })
  await settle(); assert.match(h.panel.targetsError.value, /temporary failure/)
  await h.panel.load(); await settle(); assert.equal(h.calls.targets.length, 1)
  failure = false; await h.panel.requestTargets(); await settle()
  assert.equal(h.calls.targets.length, 2); assert.equal(h.panel.targetsReady.value, true)
  assert.equal(h.calls.generate.length, 0); h.dispose()
}

// Archived cases and failed jobs are not silently modified or retried.
for (const value of [
  { ...initial(), can_generate: false, targets: undefined, targets_status: 'pending', targets_revision: undefined },
  { ...initial(), targets: undefined, targets_status: 'failed', targets_error: 'failed', targets_revision: 'old' },
]) {
  const h = harness(value); await settle()
  assert.equal(h.calls.targets.length, 0); assert.equal(h.calls.generate.length, 0); h.dispose()
}

// Old responses must not overwrite another examination after navigation.
{
  let resolveTargets
  const old = { ...initial(), targets: undefined, targets_status: 'pending', targets_revision: undefined }
  const h = harness(old, () => new Promise(resolve => { resolveTargets = resolve }))
  await settle(); assert.equal(h.calls.targets.length, 1)
  h.setServer({ ...initial(), revision: 'heatmap-b', default_slice: 8 }); h.props.examinationId = 2
  await settle(); assert.equal(h.panel.result.value.revision, 'heatmap-b')
  resolveTargets({ ...old, targets: [target], targets_status: 'ready' }); await settle()
  assert.equal(h.panel.result.value.revision, 'heatmap-b'); assert.equal(h.region.source().examinationId, 2)
  h.dispose(); assert.equal(h.timers.size, 0)
}

console.log('PASS: saved heatmaps persist across workflow refresh, target upgrades preserve image identity, and readers open without confirmation.')
