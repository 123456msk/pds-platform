// Synthetic OPFS and Web Locks shared by independent page/worker contexts.
import assert from 'node:assert/strict'
import vm from 'node:vm'
import { gzipSync } from 'node:zlib'
import { build } from 'esbuild'

const { outputFiles } = await build({
  stdin: {
    contents: "export * from './src/utils/reading/niftiCache.ts'; export { clearReadingDataCache, createReadingSession, remoteViewKey, setReadingCacheExamination, setReadingCacheScope } from './src/utils/reading/loadVolume.ts'",
    resolveDir: process.cwd(),
  },
  bundle: true, write: false, format: 'iife', globalName: 'cache', target: 'es2022',
  external: ['./externalDicom'], logOverride: { 'empty-import-meta': 'silent' },
})
const missing = () => new DOMException('Not found', 'NotFoundError')
class MemoryFile {
  kind = 'file'
  bytes = new Uint8Array()
  updated = Date.now()
  constructor(name) { this.name = name }
  async getFile() {
    const file = new File([this.bytes], this.name, { lastModified: this.updated })
    if (this.syntheticSize !== undefined) Object.defineProperty(file, 'size', { value: this.syntheticSize })
    return file
  }
  async createWritable() {
    let output = new Uint8Array()
    return {
      write: async value => { output = typeof value === 'string' ? new TextEncoder().encode(value) : new Uint8Array(value).slice() },
      close: async () => { this.bytes = output; this.updated = Date.now() },
      abort: async () => {},
    }
  }
}
class MemoryDirectory {
  kind = 'directory'
  children = new Map()
  async getFileHandle(name, { create = false } = {}) {
    if (create && !this.children.has(name)) this.children.set(name, new MemoryFile(name))
    if (this.children.get(name)?.kind !== 'file') throw missing()
    return this.children.get(name)
  }
  async getDirectoryHandle(name, { create = false } = {}) {
    if (create && !this.children.has(name)) this.children.set(name, new MemoryDirectory())
    if (this.children.get(name)?.kind !== 'directory') throw missing()
    return this.children.get(name)
  }
  async removeEntry(name, { recursive = false } = {}) {
    const target = this.children.get(name)
    if (target?.children?.size && !recursive) throw new Error('Directory is not empty')
    if (!this.children.delete(name)) throw missing()
  }
  async *entries() { yield* this.children }
}
class Locks {
  resources = new Map()
  request(name, options, callback) {
    let entry = this.resources.get(name)
    if (!entry) { entry = { readers: 0, writer: false, queued: [] }; this.resources.set(name, entry) }
    const shared = options.mode === 'shared'
    const available = () => !entry.writer && (shared || !entry.readers)
    if (options.ifAvailable && (!available() || entry.queued.length)) return Promise.resolve().then(() => callback(null))
    return new Promise((resolve, reject) => {
      const start = () => {
        if (!available()) return false
        if (shared) entry.readers++
        else entry.writer = true
        const release = () => {
          if (shared) entry.readers--
          else entry.writer = false
          while (entry.queued[0]?.()) entry.queued.shift()
        }
        Promise.resolve().then(() => callback({ name, mode: options.mode })).then(
          value => { release(); resolve(value) },
          error => { release(); reject(error) },
        )
        return true
      }
      if (entry.queued.length || !start()) entry.queued.push(start)
    })
  }
}
const root = new MemoryDirectory(), locks = new Locks()
let decodeRequests = 0
class CacheWorker {
  postMessage({ id, options }) {
    if (id === undefined) return
    decodeRequests++
    queueMicrotask(() => {
      this.onmessage({ data: { id, volume: {
        mode: 'slice', sliceIndex: options.sliceIndex, pixels: new Uint8Array([1, 2, 3]),
      } } })
      this.onmessage({ data: { idle: true } })
    })
  }
  terminate() {}
}
function context() {
  return vm.runInNewContext(outputFiles[0].text + '\ncache', {
    navigator: { storage: { getDirectory: async () => root }, locks },
    window: { location: { origin: 'https://localhost' }, setTimeout, clearTimeout },
    URL: class extends URL { constructor(value, base = 'https://localhost/') { super(value, base) } },
    Worker: CacheWorker, File, DOMException, AbortController, crypto, TextEncoder, ReadableStream, DecompressionStream,
  })
}
const firstTab = context(), otherTab = context()
const cacheDir = await root.getDirectoryHandle('pds-reading-volume-cache-v1', { create: true })
const drafts = await root.getDirectoryHandle('pds-mask-work', { create: true })
const selectedFile = await drafts.getFileHandle('unsaved.nii', { create: true })
selectedFile.bytes = new Uint8Array([1, 2, 3])
const digest = async value => Buffer.from(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value))).toString('hex')
const firstSession = 'user:session-a', otherSession = 'user:session-b'
async function seed(key, { age = 0, size = 400, scope, complete = true, index = false } = {}) {
  const id = await digest(key), updated = Date.now() - age
  const file = await cacheDir.getFileHandle(`${id}.nii`, { create: true })
  file.syntheticSize = size; file.updated = updated
  if (complete) {
    const metadata = await cacheDir.getFileHandle(`${id}.json`, { create: true })
    metadata.bytes = new TextEncoder().encode(JSON.stringify({ size, updated, scope: scope && await digest(`scope:${scope}`) }))
    metadata.updated = updated
  }
  if (index) {
    const planes = await cacheDir.getDirectoryHandle(`${id}.planes`, { create: true })
    const raw = await planes.getFileHandle('0.raw', { create: true }); raw.updated = updated
  }
  return id
}

const nifti = new Uint8Array(400)
new DataView(nifti.buffer).setInt32(0, 348, true)
const archive = new File([gzipSync(nifti)], 'selected.nii.gz')
const key = 'shared-active', activeId = await digest(key)
await firstTab.prepareNiftiFile({ file: archive, cacheScope: firstSession }, key)
await otherTab.prepareNiftiFile({ file: archive, cacheScope: firstSession }, key)
await otherTab.cleanupStaleNiftiFiles(firstSession)
await firstTab.releaseNiftiFile(key)
assert.ok(cacheDir.children.has(`${activeId}.nii`), 'another tab retains a read lease after one reader closes')
await otherTab.releaseNiftiFile(key)
assert.ok(!cacheDir.children.has(`${activeId}.nii`), 'an explicitly released copy is deletable after the last reader')
assert.equal(archive.name, 'selected.nii.gz')
assert.deepEqual(selectedFile.bytes, new Uint8Array([1, 2, 3]))

const aged = firstTab.READING_CACHE_IDLE_MS + 10000
const abandoned = await seed('abandoned-write', { age: aged, complete: false, index: true })
const expired = await seed('expired-cache', { age: aged, index: true })
const ended = await seed('finished-session', { scope: firstSession })
const recent = await seed('current-session', { age: firstTab.READING_CACHE_IDLE_MS / 2, scope: otherSession })
await otherTab.cleanupStaleNiftiFiles(firstSession)
assert.ok(!cacheDir.children.has(`${ended}.nii`))
assert.ok(cacheDir.children.has(`${expired}.nii`), 'logout cleanup only targets its own login session')
await otherTab.cleanupStaleNiftiFiles()
for (const id of [abandoned, expired]) {
  for (const suffix of ['nii', 'json', 'planes']) assert.ok(!cacheDir.children.has(`${id}.${suffix}`))
}
assert.ok(cacheDir.children.has(`${recent}.nii`), 'an unrelated login retains its recent image')
assert.ok(drafts.children.has('unsaved.nii'), 'the scan stays inside the rebuildable volume-cache namespace')

firstTab.setReadingCacheScope(firstSession)
firstTab.setReadingCacheExamination('7')
const currentCaseImages = []
for (const url of [
  '/api/examinations/7/imaging/series/2/model-input?v=1',
  '/api/examinations/7/hotspots/regional/volumes/pet?v=1',
  '/api/examinations/7/reading/jobs/76/pet/wg?v=1',
  '/api/analysis-jobs/76/artifacts/pet',
]) {
  const image = { url, streamable: false, content_id: url.includes('/artifacts/') ? 'a'.repeat(64) : undefined }
  const viewer = firstTab.createReadingSession({ examination_id: 7, image, masks: [] })
  const key = `reading:${firstTab.remoteViewKey(image)}`
  const id = await seed(key, { age: aged, size: 1.1 * 1024 ** 3, scope: firstSession })
  viewer.dispose()
  currentCaseImages.push(id)
}
await otherTab.cleanupStaleNiftiFiles()
for (const id of currentCaseImages) {
  assert.ok(cacheDir.children.has(`${id}.nii`), 'closing a viewer during the case retains the whole volume across tabs')
}
firstTab.setReadingCacheExamination('8')
await otherTab.cleanupStaleNiftiFiles()
for (const id of currentCaseImages) {
  assert.ok(!cacheDir.children.has(`${id}.nii`), 'cache maintenance can reclaim volume data after the case is left')
}

const olderLarge = await seed('larger-older', { age: 5000, size: 1.1 * 1024 ** 3 })
const newerLarge = await seed('larger-newer', { age: 2000, size: 1.1 * 1024 ** 3 })
await otherTab.cleanupStaleNiftiFiles()
assert.ok(!cacheDir.children.has(`${olderLarge}.nii`))
assert.ok(cacheDir.children.has(`${newerLarge}.nii`), 'budgets are enforced across all persisted stages, from oldest to newest')
for (let index = 0; index <= firstTab.READING_CACHE_MAX_FILES; index++) await seed(`small-${index}`, { age: 200 - index })
await otherTab.cleanupStaleNiftiFiles()
assert.equal([...cacheDir.children.keys()].filter(name => name.endsWith('.nii')).length, firstTab.READING_CACHE_MAX_FILES)

// A delayed logout cleanup must not stop a reader or evict pixels from a newer login.
const source = { image: { url: '/api/examinations/1/model-input?v=a', streamable: true }, masks: [] }
const signal = new AbortController().signal, options = { mode: 'slice', sliceIndex: 2 }
firstTab.setReadingCacheScope(firstSession)
const oldReader = firstTab.createReadingSession(source)
await oldReader.load(options, signal)
firstTab.setReadingCacheScope(otherSession)
const newReader = firstTab.createReadingSession(source)
await newReader.load(options, signal)
const beforeCleanup = decodeRequests
await firstTab.clearReadingDataCache(firstSession)
await assert.rejects(oldReader.load(options, signal), { name: 'AbortError' })
const reused = await newReader.load(options, signal)
assert.equal(reused.sliceIndex, 2)
assert.equal(decodeRequests, beforeCleanup, 'new-session pixels survive the old session cleanup')
newReader.dispose()
console.log('PASS: cross-tab leases, open-examination volume retention, idle and logout cleanup, shared disk limits, untouched Mask drafts, and delayed logout isolation.')
