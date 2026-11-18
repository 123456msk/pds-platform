// Run with: node scripts/check-local-save.mjs (no browser, disk fixtures, or added dependencies).
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join, dirname, basename } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { build } from 'esbuild'

const frontend = dirname(dirname(fileURLToPath(import.meta.url)))
const temporary = await mkdtemp(join(tmpdir(), 'pds-local-save-'))
Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true })
globalThis.window = {}
let clock = 1000
class Handle {
  constructor(name, bytes) { this.name = name; this.kind = 'file'; this.bytes = new Uint8Array(bytes); this.modified = ++clock; this.permission = 'granted'; this.writes = 0 }
  async getFile() { return new File([this.bytes], this.name, { lastModified: this.modified }) }
  async isSameEntry(other) { return this === other }
  async queryPermission() { return this.permission }
  async requestPermission() { this.requested = true; return this.permission }
  async createWritable() {
    this.writes++; const chunks = [], handle = this
    return new WritableStream({
      write(chunk) { if (handle.fail) throw new Error('simulated write failure'); chunks.push(new Uint8Array(chunk)) },
      close() { handle.bytes = new Uint8Array(chunks.reduce((sum, chunk) => sum + chunk.length, 0)); let offset = 0; for (const chunk of chunks) { handle.bytes.set(chunk, offset); offset += chunk.length }; handle.modified = ++clock },
    })
  }
}
const bytes = async file => new Uint8Array(await file.arrayBuffer())
const encodeGzip = async value => new Uint8Array(await new Response(new Blob([value]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer())
const decodeGzip = async value => new Uint8Array(await new Response(new Blob([value]).stream().pipeThrough(new DecompressionStream('gzip'))).arrayBuffer())
let checks = 0
async function check(name, fn) { await fn(); checks++; process.stdout.write(`ok ${checks} - ${name}\n`) }
try {
  const outfile = join(temporary, 'production-save.mjs')
  await build({
    absWorkingDir: frontend, bundle: true, platform: 'node', format: 'esm', outfile, logLevel: 'silent',
    banner: { js: `import { createRequire as __createRequire } from 'node:module'; const require=__createRequire(import.meta.url);` },
    stdin: { resolveDir: frontend, contents: `export * from './src/utils/reading/localFileAccess.ts'; export * from './src/utils/reading/localMaskPersistence.ts'; export * from './src/utils/reading/maskFiles.ts'; export * from './src/utils/reading/maskDrafts.ts'; export { getExternalMaskEdits, saveExternalMaskEdits } from './src/utils/reading/externalMasks.ts';` },
    plugins: [{ name: 'synthetic-worker-output', setup(plugin) {
      plugin.onResolve({ filter: /\/maskTranslation$|^\.\/maskTranslation$/ }, () => ({ path: 'maskTranslation', namespace: 'synthetic' }))
      plugin.onLoad({ filter: /.*/, namespace: 'synthetic' }, () => ({ contents: `export async function bakeEditedMaskFiles(source) { return globalThis.__bakeMasks(source) }` }))
    } }],
  })
  const api = await import(pathToFileURL(outfile).href)
  globalThis.__bakeMasks = async source => Promise.all(api.maskWorkingSource(source).masks.map(async mask => {
    let value = await bytes(mask.file)
    if (value[0] === 31 && value[1] === 139) value = await decodeGzip(value)
    const changes = [...api.getExternalMaskEdits(source, mask.id), ...api.getMaskDraft(source.id, mask.id).history.getChanges()]
    for (const change of changes) value[change.index] = change.label
    return { id: mask.id, file: new File([value], mask.id + '.nii') }
  }))
  async function fixture(id, names = ['mask.nii']) {
    const handles = await Promise.all(names.map(async name => new Handle(name, /\.gz$/i.test(name) ? await encodeGzip(new Uint8Array(8)) : new Uint8Array(8))))
    const masks = await Promise.all(handles.map(async (handle, index) => {
      const file = await handle.getFile(); api.registerLocalFileAccess(file, handle)
      return { id: 'm' + index, zone: 'm' + index, file, name: file.name, label: file.name }
    }))
    return { source: { id, label: id, editable: true, image: { file: new File([new Uint8Array(8)], 'image.nii'), shape: [2, 2, 2] }, masks }, handles }
  }
  const edit = (source, index, voxel, before, after) => api.getMaskDraft(source.id, source.masks[index].id).history.writeGlobal(voxel, before, after)
  await check('patient mask patches are per zone and relative to the latest saved edits', async () => {
    const source = { id: 'patient-patch', masks: ['wg', 'pz', 'tz'].map(zone => ({ id: zone, zone })) }
    edit(source, 1, 2, 0, 1)
    edit(source, 2, 2, 0, 1)
    assert.equal(api.sourceMaskPatch(source, undefined), undefined)
    assert.equal(api.sourceMaskPatch(source, 1), undefined)
    assert.deepEqual(api.sourceMaskPatch(source, 2), { pz: [{ index: 2, label: 1 }], tz: [{ index: 2, label: 1 }] })
    api.markSourceMasksSaved(source.id, undefined, true)
    edit(source, 1, 2, 1, 0)
    edit(source, 0, 3, 0, 1)
    assert.deepEqual(api.sourceMaskPatch(source, 2), { pz: [{ index: 2, label: 0 }], wg: [{ index: 3, label: 1 }] })
    api.commitMaskFileOperation(source.id, new Map(), { memoryBytes: 0, undo() {}, redo() {} })
    assert.equal(api.sourceMaskPatch(source, 2), undefined)
  })
  await check('opened File survives worker clone with the correct writable handle', async () => {
    const handle = new Handle('same-name.nii', [0]), original = await handle.getFile()
    api.registerLocalFileAccess(original, handle)
    const clone = structuredClone({ source: { file: original }, records: [{ file: original }] })
    assert.equal(clone.source.file, clone.records[0].file)
    api.inheritLocalFileAccess(original, clone.records[0].file)
    assert.equal(api.localFileHandle(clone.source.file), handle)
  })
  await check('Save overwrites the opened source and a second edit uses the baked baseline', async () => {
    const { source, handles } = await fixture('twice')
    edit(source, 0, 1, 0, 1)
    await api.saveLocalSourceMasks([source])
    assert.equal(handles[0].bytes[1], 1); assert.equal(handles[0].writes, 1); assert.equal(api.sourceMaskDirty(source.id), false)
    assert.equal(api.getMaskDraft(source.id, 'm0').history.getChanges().length, 0)
    edit(source, 0, 2, 0, 1); await api.saveLocalSourceMasks([source])
    assert.deepEqual([...handles[0].bytes], [0, 1, 1, 0, 0, 0, 0, 0]); assert.equal(handles[0].writes, 2)
  })
  await check('.nii writes raw bytes; .nii.gz writes a valid gzip with identical voxel bytes', async () => {
    const { source, handles } = await fixture('gzip', ['a.nii', 'b.nii.gz'])
    edit(source, 0, 1, 0, 1); edit(source, 1, 1, 0, 1)
    await api.saveLocalSourceMasks([source])
    assert.notEqual(handles[0].bytes[0], 31); assert.deepEqual(handles[1].bytes.slice(0, 2), new Uint8Array([31, 139]))
    assert.deepEqual(await decodeGzip(handles[1].bytes), handles[0].bytes)
  })
  await check('permission denial preserves edits and does not start a write', async () => {
    const { source, handles } = await fixture('denied'); handles[0].permission = 'denied'; edit(source, 0, 1, 0, 1)
    await assert.rejects(api.saveLocalSourceMasks([source]), /写入权限/)
    assert.equal(handles[0].writes, 0); assert.equal(api.sourceMaskDirty(source.id), true)
  })
  await check('partial failure retains dirty data; discard and further edits use readable baselines', async () => {
    const { source, handles } = await fixture('partial', ['first.nii', 'second.nii'])
    edit(source, 0, 1, 0, 1); edit(source, 1, 2, 0, 1); handles[1].fail = true
    await assert.rejects(api.saveLocalSourceMasks([source]), /simulated write failure/)
    assert.equal(handles[0].bytes[1], 1); assert.equal(handles[1].bytes[2], 0); assert.equal(api.sourceMaskDirty(source.id), true)
    assert.equal((await bytes(api.maskWorkingSource(source).masks[1].file))[2], 1)
    api.discardMaskFiles(source.id)
    assert.equal((await bytes(api.maskWorkingSource(source).masks[0].file))[1], 1)
    assert.equal((await bytes(api.maskWorkingSource(source).masks[1].file))[2], 0)
    handles[1].fail = false; edit(source, 1, 3, 0, 1); await api.saveLocalSourceMasks([source])
    assert.equal(handles[0].bytes[1], 1); assert.equal(handles[1].bytes[2], 0); assert.equal(handles[1].bytes[3], 1)
    assert.equal(api.sourceMaskDirty(source.id), false)
  })
  await check('two masks cannot overwrite the same target or the original image', async () => {
    const { source, handles } = await fixture('collision', ['first.nii', 'second.nii'])
    api.registerLocalFileAccess(source.masks[1].file, handles[0])
    await assert.rejects(api.chooseMaskTargets(source.masks.map(mask => mask.file), []), /同一个文件/)
    await assert.rejects(api.chooseMaskTargets([source.masks[0].file], [source.masks[1].file]), /原始影像/)
    assert.equal(handles[0].writes, 0)
  })
  await check('a save cannot overwrite an image from another unmodified source', async () => {
    const { source, handles } = await fixture('other-image')
    const otherImage = await handles[0].getFile(); api.registerLocalFileAccess(otherImage, handles[0]); edit(source, 0, 1, 0, 1)
    await assert.rejects(api.saveLocalSourceMasks([source], { imageFiles: [source.image.file, otherImage] }), /原始影像/)
    assert.equal(handles[0].writes, 0); assert.equal(api.sourceMaskDirty(source.id), true)
  })
  await check('external modification and cancellation leave the target untouched', async () => {
    const { source, handles } = await fixture('external'); handles[0].modified++
    await assert.rejects(api.saveLocalSourceMasks([source]), /其他程序修改/)
    assert.equal(handles[0].writes, 0)
    const { source: second, handles: secondHandles } = await fixture('cancel')
    const [target] = await api.chooseMaskTargets([second.masks[0].file], [])
    const abort = new AbortController(); abort.abort()
    await assert.rejects(api.writeMaskTarget(target, second.masks[0].file, abort.signal), { name: 'AbortError' })
    assert.equal(secondHandles[0].writes, 0)
  })
  await check('new/ZIP mask chooses a destination once and reuses it for subsequent saves', async () => {
    const handle = new Handle('new-mask.nii', new Uint8Array()), file = new File([new Uint8Array(8)], 'archive/path/new-mask.nii')
    let prompts = 0; window.showSaveFilePicker = async () => { prompts++; return handle }
    const [target] = await api.chooseMaskTargets([file], []); await api.writeMaskTarget(target, file)
    await api.chooseMaskTargets([file], []); assert.equal(prompts, 1); assert.equal(handle.writes, 1)
    delete window.showSaveFilePicker
  })
  await check('mixed opened and new masks request source permission before opening a destination picker', async () => {
    const { source, handles } = await fixture('mixed'); const events = []
    handles[0].permission = 'prompt'
    handles[0].requestPermission = async () => { events.push('permission'); handles[0].permission = 'granted'; return 'granted' }
    const file = new File([new Uint8Array(8)], 'new.nii'), handle = new Handle('new.nii', [])
    window.showSaveFilePicker = async () => { events.push('picker'); return handle }
    const targets = await api.chooseMaskTargets([source.masks[0].file, file], [])
    assert.deepEqual(events, ['permission', 'picker']); assert.equal(targets.length, 2)
    delete window.showSaveFilePicker
  })
  await check('consumed activation resumes on another Save without losing permission or edits', async () => {
    const activation = { isActive: true }; navigator.userActivation = activation
    const { source, handles } = await fixture('activation'); handles[0].permission = 'prompt'
    handles[0].requestPermission = async () => { handles[0].permission = 'granted'; activation.isActive = false; return 'granted' }
    const file = new File([new Uint8Array(8)], 'next.nii'), handle = new Handle('next.nii', [])
    let prompts = 0; window.showSaveFilePicker = async () => { prompts++; return handle }
    await assert.rejects(api.chooseMaskTargets([source.masks[0].file, file], []), { name: 'MaskSaveNeedsGesture' })
    assert.equal(prompts, 0); assert.equal(handles[0].writes, 0)
    activation.isActive = true
    assert.equal((await api.chooseMaskTargets([source.masks[0].file, file], [])).length, 2)
    assert.equal(prompts, 1)
    delete navigator.userActivation; delete window.showSaveFilePicker
  })
  await check('a rejected destination can be selected again without retaining the source-image handle', async () => {
    const imageHandle = new Handle('original.nii', [1, 2]), image = await imageHandle.getFile()
    api.registerLocalFileAccess(image, imageHandle)
    const mask = new File([new Uint8Array(8)], 'new-mask.nii')
    window.showSaveFilePicker = async () => imageHandle
    await assert.rejects(api.chooseMaskTargets([mask], [image]), /原始影像/)
    assert.equal(api.localFileHandle(mask), undefined)
    const target = new Handle('safe-mask.nii', [])
    window.showSaveFilePicker = async () => target
    assert.equal((await api.chooseMaskTargets([mask], [image]))[0].handle, target)
    assert.deepEqual([...imageHandle.bytes], [1, 2]); delete window.showSaveFilePicker
  })
  await check('unsupported browsers report direct-write limitation without falsely saving', async () => {
    await assert.rejects(api.chooseMaskTargets([new File([new Uint8Array(8)], 'unknown.nii')], []), /Chrome 或 Edge/)
  })
  process.stdout.write(`Passed ${checks} local-save checks. Worker baking is a synthetic byte fixture; browser permission dialogs require UI verification.\n`)
} finally {
  assert.equal(dirname(temporary), tmpdir()); assert.ok(basename(temporary).startsWith('pds-local-save-'))
  await rm(temporary, { recursive: true, force: true })
}
