// Run from frontend: node scripts/check-reading-indexed-mpr.mjs
import assert from 'node:assert/strict'
import vm from 'node:vm'
import { build } from 'esbuild'

const { outputFiles } = await build({
  stdin: {
    contents: "export { MAX_INDEXED_ORTHOGONAL_FRAME_BYTES, readIndexedOrthogonalPlane } from './src/utils/reading/orthogonalCache'",
    resolveDir: process.cwd(),
  },
  bundle: true, write: false, format: 'iife', globalName: 'orthogonal', target: 'es2022',
  plugins: [{ name: 'indexed-reader-fixture', setup(builder) {
    builder.onResolve({ filter: /^\.\/indexedNiftiStore$/ }, () => ({ path: 'reader', namespace: 'fixture' }))
    builder.onLoad({ filter: /.*/, namespace: 'fixture' }, () => ({ contents: 'export const prepareIndexedNifti = fixturePrepare;' }))
  } }],
})

const builds = new Map(), reads = new Map()
const context = vm.runInNewContext(`${outputFiles[0].text}\northogonal`, {
  ReadableStream, DOMException,
  async fixturePrepare(key, scope, open, signal, progress, { parentKey, validate }) {
    assert.equal(scope, 'user:session')
    assert.ok(key.includes(parentKey))
    assert.ok(!builds.has(key), 'both planes share the same index builder')
    builds.set(key, 0)
    const { stream, total } = await open()
    const file = new Blob(await Array.fromAsync(stream))
    assert.equal(file.size, total)
    validate(new Uint8Array(await file.slice(0, 544).arrayBuffer()), file.size)
    builds.set(key, file.size)
    return { size: file.size, slice: (start, end) => {
      reads.set(key, (reads.get(key) ?? 0) + end - start)
      return file.slice(start, end)
    } }
  },
})

const dims = [113, 97, 45], offset = 352, voxels = dims.reduce((size, dimension) => size * dimension)
for (const bytesPerVoxel of [1, 2, 4, 8]) {
  const parent = `source:${bytesPerVoxel}`
  const source = new Uint8Array(offset + voxels * 2 * bytesPerVoxel)
  for (let index = offset; index < source.length; index++) source[index] = index * 203 ^ index >>> 8
  const sourceFile = new Blob([source]), slabReads = []
  const file = { slice(start, end) { slabReads.push([start, end]); return sourceFile.slice(start, end) } }
  const frame = { file, offset, dimensions: dims, bytesPerVoxel, frameIndex: 1 }

  const requests = [[0, 0], [1, 0], [0, 112], [1, 96], [0, 27], [1, 48]]
  const check = async ([axis, index]) => {
    const result = await context.readIndexedOrthogonalPlane(parent, frame, axis, index, 'user:session')
    const actual = new Uint8Array(result.bytes), expected = new Uint8Array(actual.length)
    const stride = dims[1 - axis]
    for (let z = 0; z < dims[2]; z++) for (let row = 0; row < stride; row++) {
      const [x, y] = axis === 0 ? [index, row] : [row, index]
      const start = offset + (voxels + x + dims[0] * (y + dims[1] * z)) * bytesPerVoxel
      expected.set(source.subarray(start, start + bytesPerVoxel), (z * stride + row) * bytesPerVoxel)
    }
    assert.deepEqual(actual, expected, `axis ${axis}, voxel bytes ${bytesPerVoxel}, index ${index}`)
  }
  await Promise.all(requests.slice(0, 2).map(check))
  const [key] = [...builds.keys()].filter(key => key.includes(parent))
  assert.ok(reads.get(key) < builds.get(key) * .6, 'first two orthogonal planes read only their covered bricks')
  assert.equal(slabReads.reduce((total, [start, end]) => total + end - start, 0), voxels * bytesPerVoxel,
    'building a shared index streams only the selected native frame')
  const inputReads = slabReads.length
  for (const request of requests.slice(2)) await check(request)
  assert.equal(slabReads.length, inputReads, 'subsequent planes do not reread the source volume')
}
assert.equal(context.MAX_INDEXED_ORTHOGONAL_FRAME_BYTES, 256 * 1024 * 1024)
const largeFrame = { file: { slice() { assert.fail('an oversized frame must not be read') } }, offset,
  dimensions: [440, 440, 639], bytesPerVoxel: 8, frameIndex: 0 }
assert.equal(await context.readIndexedOrthogonalPlane('large-pet', largeFrame, 0, 370, 'user:session'), undefined)
assert.equal(builds.size, 4, 'IndexedDB does not allocate another copy of a very large frame')
console.log('PASS: HTTP MPR reuses one packed native-frame index and reads only the bricks touched by either orthogonal plane.')
