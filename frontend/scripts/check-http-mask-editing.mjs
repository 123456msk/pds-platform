// Run from frontend: node scripts/check-http-mask-editing.mjs
import assert from 'node:assert/strict'
import vm from 'node:vm'
import { gzipSync, gunzipSync } from 'node:zlib'
import { build } from 'esbuild'

const { outputFiles } = await build({
  entryPoints: ['./src/utils/reading/maskMove.worker.ts'], bundle: true, write: false, format: 'iife', target: 'es2022',
})
const dimensions = [16, 16, 8]
const voxelCount = dimensions.reduce((size, dimension) => size * dimension, 1)
const sourceHeader = new Uint8Array(352), view = new DataView(sourceHeader.buffer)
view.setInt32(0, 348, true)
view.setInt16(40, 3, true)
dimensions.forEach((value, axis) => {
  view.setInt16(42 + axis * 2, value, true)
  view.setFloat32(80 + axis * 4, 1, true)
})
view.setInt16(70, 2, true)
view.setInt16(72, 8, true)
view.setFloat32(108, 352, true)
view.setFloat32(112, 1, true)
sourceHeader.set([110, 43, 49, 0], 344)
const index = (x, y, z) => x + dimensions[0] * (y + dimensions[1] * z)
const raw = new Uint8Array(352 + voxelCount)
raw.set(sourceHeader)
raw[352 + index(0, 0, 0)] = 1
raw[352 + index(15, 3, 4)] = 1
raw[352 + index(6, 2, 7)] = 1
const compressedSource = gzipSync(raw)

const geometry = { dimensions, spacing: [1, 1, 1], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1], origin: [5, 6, 7], verified: true }
const masks = ['wg', 'pz', 'tz'].map(zone => ({ zone, id: zone, url: `/api/test/${zone}`, name: `${zone}.nii.gz` }))
const source = { id: 'job-7-t2w', job_id: 7, kind: 't2w', masks }
const requests = []
let send
const self = { postMessage: message => { if (message.progress === undefined) send(message) } }
vm.runInNewContext(outputFiles[0].text, {
  self, navigator: {}, location: { origin: 'http://10.1.2.3:5180' }, URL, TextEncoder, DataView, ArrayBuffer, Uint8Array, File, Blob, Response, CompressionStream,
  fetch(url, options) {
    assert.equal(options.credentials, 'same-origin')
    const mode = url.searchParams.get('reading')
    requests.push([url.pathname, mode])
    if (mode === 'header') return new Response(raw.slice(0, 544), { headers: { 'X-Nifti-Size': String(raw.length), 'X-Nifti-Revision': 'first' } })
    assert.equal(mode, 'range')
    assert.equal(url.searchParams.get('revision'), 'first')
    const start = Number(url.searchParams.get('start')), end = Number(url.searchParams.get('end'))
    assert.ok(end - start <= 4 * 1024 * 1024)
    // The server reads the uncompressed ranges of its gzip artifact.
    return new Response(gunzipSync(compressedSource).subarray(start, end))
  },
})

function run(overrides = {}) {
  return new Promise(resolve => {
    send = resolve
    void self.onmessage({ data: { source, geometry, buffered: true, ids: ['wg'], delta: [1, 0, 1], paths: ['wg.nii'],
      maskChanges: { wg: [{ index: index(4, 3, 2), label: 1 }] }, changes: [], stageKeys: [], directory: 'unused', ...overrides } })
  })
}
const moved = await run()
assert.equal(moved.error, undefined)
assert.equal(moved.movedVoxels, 2)
assert.equal(moved.clippedVoxels, 2)
const movedFile = moved.files[0].file
const result = new Uint8Array(await movedFile.arrayBuffer())
const expected = new Uint8Array(voxelCount)
expected[index(1, 0, 1)] = 1
expected[index(5, 3, 3)] = 1
assert.deepEqual(result.slice(352), expected)
assert.deepEqual(requests, [['/api/test/wg', 'header'], ['/api/test/wg', 'range']])

const saved = await run({ source: { ...source, masks: [{ ...masks[0], file: movedFile, url: '' }, ...masks.slice(1)] },
  paths: ['wg.nii', 'pz.nii', 'tz.nii'], ids: ['wg', 'pz', 'tz'], delta: [0, 0, 0], maskChanges: {} })
assert.equal(saved.error, undefined)
assert.deepEqual(Array.from(saved.files, entry => entry.file.name), ['wg.nii.gz', 'pz.nii.gz', 'tz.nii.gz'])
const savedFiles = await Promise.all(saved.files.map(async entry => gunzipSync(Buffer.from(await entry.file.arrayBuffer()))))
assert.deepEqual(savedFiles[0], Buffer.from(result))
assert.deepEqual(savedFiles[1].subarray(352), Buffer.from(raw.slice(352)))
assert.deepEqual(savedFiles[2].subarray(352), Buffer.from(raw.slice(352)))
assert.deepEqual(requests.slice(2), [['/api/test/pz', 'header'], ['/api/test/tz', 'header'], ['/api/test/pz', 'range'], ['/api/test/tz', 'range']])

const excessive = await run({ geometry: { ...geometry, dimensions: [512, 512, 650] } })
assert.match(excessive.error, /HTTP.*内存上限/)
assert.equal(requests.length, 6, 'oversize operations do not start reading masks')

const { outputFiles: apiBuild } = await build({
  entryPoints: ['./src/api/reading.ts'], bundle: true, write: false, format: 'iife', globalName: 'api', target: 'es2022',
  plugins: [{ name: 'mask-upload-fixture', setup(builder) {
    builder.onResolve({ filter: /(?:^\.\/client$|\.\.\/utils\/(?:recordEditing|reading\/sourceRevision)$)/ }, args => ({ path: args.path, namespace: 'fixture' }))
    builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({ contents: `
      export const request = captureUpload;
      export const registerRecordResponse = () => {};
      export const reconcileReadingSources = () => {};
    ` }))
  } }],
})
const api = vm.runInNewContext(`${apiBuild[0].text}\napi.readingApi`, { FormData, File, CustomEvent, URLSearchParams,
  window: { dispatchEvent() {} },
  async captureUpload(path, request) {
    assert.equal(path, '/examinations/3/reading/revisions/files')
    assert.equal(request.method, 'POST')
    assert.equal(request.body.get('base_source_id'), source.id)
    assert.equal(request.body.get('base_grid_id'), 'grid-1')
    assert.equal(request.body.get('base_image_content_id'), 'image-1')
    assert.equal(request.body.get('base_mask_revision'), 'mask-2')
    for (const [index, file] of request.body.getAll('mask_files').entries()) {
      assert.equal(file.name, saved.files[index].file.name)
      assert.deepEqual(await file.arrayBuffer(), await saved.files[index].file.arrayBuffer(), 'gzip payload is uploaded byte-for-byte')
    }
    return { workflow: {} }
  },
})
await api.saveFiles(3, { ...source, image: { geometry: { grid_id: 'grid-1' }, content_id: 'image-1' }, mask_revision: 'mask-2' },
  saved.files.map(({ id, file }) => ({ zone: id, file })))

console.log('PASS: HTTP clinical Mask translation preserves exact clipped/edited voxels; full-mask saves reuse local files and validate memory limits.')
