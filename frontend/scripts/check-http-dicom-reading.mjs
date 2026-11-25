// Run from frontend: node scripts/check-http-dicom-reading.mjs
import assert from 'node:assert/strict'
import vm from 'node:vm'
import { build } from 'esbuild'

const [app, worker] = await Promise.all([
  build({ entryPoints: ['./src/utils/reading/externalDicom.ts'], external: ['./loadVolume'], bundle: true,
    write: false, format: 'iife', globalName: 'reading', target: 'es2022', logOverride: { 'empty-import-meta': 'silent' } }),
  build({ entryPoints: ['./src/utils/reading/dicomPixel.worker.ts'], bundle: true, write: false, format: 'iife', target: 'es2022',
    plugins: [{ name: 'native-dicom-only', setup(builder) {
      builder.onResolve({ filter: /^\.\/dicomCodecs$/ }, () => ({ path: 'codec', namespace: 'test' }))
      builder.onLoad({ filter: /.*/, namespace: 'test' }, () => ({ contents: 'export function decodeCompressed() { throw new Error("Unexpected compressed pixels") }' }))
    } }] }),
])

function element(group, name, vr, value) {
  let data
  if (typeof value === 'number') { data = Buffer.alloc(2); data.writeUInt16LE(value) }
  else if (typeof value === 'string') data = Buffer.from(value.length % 2 ? value + (vr === 'UI' ? '\0' : ' ') : value)
  else data = value
  const wide = vr === 'OW', header = Buffer.alloc(wide ? 12 : 8)
  header.writeUInt16LE(group, 0); header.writeUInt16LE(name, 2); header.write(vr, 4)
  if (wide) header.writeUInt32LE(data.length, 8)
  else header.writeUInt16LE(data.length, 6)
  return [header, data]
}
const width = 1024, height = 1024, slices = 13
const expected = (x, y, z) => 2 * (x + 3 * y + 101 * z) - 1024
const files = Array.from({ length: slices }, (_, z) => {
  const pixels = Buffer.alloc(width * height * 2)
  for (let y = 0; y < height; y++) for (let x = 0; x < width; x++) {
    pixels.writeUInt16LE(x + 3 * y + 101 * z, 2 * (x + width * y))
  }
  return new File([Buffer.alloc(128), Buffer.from('DICM'), ...[
    [0x0002, 0x0010, 'UI', '1.2.840.10008.1.2.1'], [0x0008, 0x0060, 'CS', 'CT'],
    [0x0020, 0x000d, 'UI', '2.25.101'], [0x0020, 0x000e, 'UI', '2.25.102'],
    [0x0020, 0x0013, 'IS', String(z + 1)], [0x0020, 0x0032, 'DS', `11\\22\\${33 + 2 * z}`],
    [0x0020, 0x0037, 'DS', '1\\0\\0\\0\\1\\0'], [0x0028, 0x0002, 'US', 1],
    [0x0028, 0x0004, 'CS', 'MONOCHROME2'], [0x0028, 0x0010, 'US', height],
    [0x0028, 0x0011, 'US', width], [0x0028, 0x0030, 'DS', '0.8\\0.5'],
    [0x0028, 0x0100, 'US', 16], [0x0028, 0x0101, 'US', 16], [0x0028, 0x0102, 'US', 15],
    [0x0028, 0x0103, 'US', 0], [0x0028, 0x1052, 'DS', '-1024'], [0x0028, 0x1053, 'DS', '2'],
    [0x7fe0, 0x0010, 'OW', pixels],
  ].flatMap(parts => element(...parts))], `slice-${z}.dcm`)
}).reverse()

const requests = []
class PixelWorker {
  constructor(url) {
    assert.match(url.pathname, /\/dicomPixel\.worker\.ts$/, 'HTTP must avoid the OPFS staging worker')
    this.self = { postMessage: data => this.onmessage({ data }) }
    vm.runInNewContext(worker.outputFiles[0].text, { self: this.self, TextDecoder })
  }
  postMessage(data) { requests.push(data); queueMicrotask(() => this.self.onmessage({ data })) }
  terminate() {}
}
const runtime = vm.createContext({
  Worker: PixelWorker, navigator: {}, crypto: { getRandomValues: crypto.getRandomValues.bind(crypto) },
  URL: class extends URL { constructor(url, base = 'http://pds.test/') { super(url, base) } }, TextDecoder, DOMException,
})
vm.runInContext(app.outputFiles[0].text, runtime)
const { decodeLocalDicom, clearDicomFrameCache } = runtime.reading
const options = { mode: 'slice', frameIndex: 0, signal: new AbortController().signal, maxPixelBytes: 16 * 1024 * 1024, maxTextureDimension: 2048 }
const axial = await decodeLocalDicom(files, { ...options, sliceAxis: 2, sliceIndex: 4 })
assert.equal(axial.pixels[201 + width * 300], expected(201, 300, 4))
assert.deepEqual(Array.from(axial.origin), [11, 22, 41])

// The decoded frame is larger than the 48 MiB memory limit. Each orthogonal
// plane scans one slab at a time while retaining exact rescaled pixels and LPS.
const before = requests.length
const sagittal = await decodeLocalDicom(files, { ...options, sliceAxis: 0, sliceIndex: 201 })
const coronal = await decodeLocalDicom(files, { ...options, sliceAxis: 1, sliceIndex: 300 })
assert.equal(requests.length - before, 2 * slices)
assert.ok(requests.every(request => /^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/.test(request.source)))
assert.deepEqual(Array.from(sagittal.origin), [111.5, 22, 33])
assert.deepEqual(Array.from(coronal.origin), [11, 262, 33])
for (let z = 0; z < slices; z++) {
  for (let y = 0; y < height; y++) assert.equal(sagittal.pixels[y + height * z], expected(201, y, z))
  for (let x = 0; x < width; x++) assert.equal(coronal.pixels[x + width * z], expected(x, 300, z))
}
clearDicomFrameCache()
await new Promise(resolve => setImmediate(resolve))
console.log('PASS: local native DICOM axial and >48 MiB orthogonal reads work without randomUUID or OPFS, with exact rescaled pixels.')
