/** Writable handles stay on the UI thread and are never uploaded or put in a worker. */
export type LocalFileHandle = FileSystemFileHandle & {
  queryPermission(options: { mode: 'readwrite' }): Promise<PermissionState>
  requestPermission(options: { mode: 'readwrite' }): Promise<PermissionState>
}
interface Origin { handle: LocalFileHandle; size: number; lastModified: number }
type Directory = FileSystemDirectoryHandle & { values(): AsyncIterableIterator<FileSystemHandle> }
type Pickers = Window & {
  showOpenFilePicker?: (options: { multiple: boolean }) => Promise<LocalFileHandle[]>
  showDirectoryPicker?: (options: { id: string; mode: 'read' | 'readwrite' }) => Promise<Directory>
  showSaveFilePicker?: (options: { suggestedName: string; types: { description: string; accept: Record<string, string[]> }[] }) => Promise<LocalFileHandle>
}
const origins = new WeakMap<File, Origin>()
const basename = (name: string) => name.split(/[\\/]/).pop() || 'Mask.nii'
export function localFileHandle(file: File) { return origins.get(file)?.handle }
export function inheritLocalFileAccess(original: File, copy: File) {
  const origin = origins.get(original)
  if (origin) origins.set(copy, origin)
}
export function registerLocalFileAccess(file: File, handle: LocalFileHandle) {
  origins.set(file, { handle, size: file.size, lastModified: file.lastModified })
}
async function handleFiles(handles: FileSystemHandle[]): Promise<File[]> {
  const entries: { handle: LocalFileHandle; path: string }[] = [], files: File[] = []
  async function walk(handle: FileSystemHandle, path = '') {
    if (handle.kind === 'file') {
      entries.push({ handle: handle as LocalFileHandle, path })
      if (entries.length > 10000) throw new Error('一次最多打开 10000 个文件，请分批添加')
    } else for await (const child of (handle as Directory).values()) await walk(child, path + handle.name + '/')
  }
  for (const handle of handles) await walk(handle)
  for (let index = 0; index < entries.length; index += 16) {
    const batch = await Promise.all(entries.slice(index, index + 16).map(async ({ handle, path }) => {
      const original = await handle.getFile()
      // File.name survives structured cloning; webkitRelativePath does not.
      const file = path ? new File([original], path + original.name, { type: original.type, lastModified: original.lastModified }) : original
      registerLocalFileAccess(file, handle); return file
    }))
    files.push(...batch)
  }
  return files
}
export function pickLocalFiles(): Promise<File[]> | undefined {
  const picker = (window as Pickers).showOpenFilePicker
  return picker?.call(window, { multiple: true }).then(handleFiles)
}
export function pickLocalDirectory(): Promise<File[]> | undefined {
  const picker = (window as Pickers).showDirectoryPicker
  return picker?.call(window, { id: 'pds-open-images', mode: 'readwrite' }).then(handle => handleFiles([handle]))
}
export function supportsLocalMaskSourceSave(): boolean {
  return typeof (window as Pickers).showSaveFilePicker === 'function'
}
export function droppedLocalFiles(transfer: DataTransfer): Promise<File[]> | undefined {
  const items = Array.from(transfer.items).filter(item => item.kind === 'file') as (DataTransferItem & { getAsFileSystemHandle?: () => Promise<FileSystemHandle | null> })[]
  if (!items.length || items.some(item => !item.getAsFileSystemHandle)) return
  // The handle requests must start inside the drop event, before its data store closes.
  const handles = items.map(item => item.getAsFileSystemHandle!())
  return Promise.all(handles).then(values => handleFiles(values.filter((value): value is FileSystemHandle => !!value)))
}
export interface MaskTarget { file: File; handle: LocalFileHandle; name: string }
/** A permission dialog may consume a click. Preserve all edits and resume on the next Save. */
export class MaskSaveNeedsGesture extends Error {
  constructor(message: string) { super(message); this.name = 'MaskSaveNeedsGesture' }
}
function requireSaveGesture(message: string) {
  if (navigator.userActivation && !navigator.userActivation.isActive) throw new MaskSaveNeedsGesture(message)
}
function directWriteUnavailable() {
  return new Error(window.isSecureContext === false
    ? '当前地址不能直接写回本地文件。请使用 HTTPS 或本机 localhost / 127.0.0.1 地址打开；修改仍保留，可先导出工作区 ZIP。'
    : '此浏览器不能写回本地文件。请用 Chrome 或 Edge 打开；也可使用“导出工作区 ZIP”保留修改。')
}
async function grantWrite(handle: LocalFileHandle) {
  if (await handle.queryPermission({ mode: 'readwrite' }) === 'granted') return
  const message = '请再次点击“保存修改”并允许写入 Mask 文件；已选择的文件和修改均已保留。'
  requireSaveGesture(message)
  let permission: PermissionState
  try { permission = await handle.requestPermission({ mode: 'readwrite' }) }
  catch (error) {
    if (error instanceof DOMException && error.name === 'SecurityError') throw new MaskSaveNeedsGesture(message)
    throw error
  }
  if (permission !== 'granted') throw new Error(`未获得 ${handle.name} 的写入权限，修改仍保留在工作区；请再次点击保存并允许写入`)
}
/** Obtain permissions and destinations before baking large masks or doing disk writes. */
export async function chooseMaskTargets(files: File[], imageFiles: File[]): Promise<MaskTarget[]> {
  const pickers = window as Pickers, missing = files.filter(file => !origins.has(file))
  if (missing.length && !pickers.showSaveFilePicker) throw directWriteUnavailable()
  // Never overlap a permission prompt with a file picker. A mixed selection used
  // to query existing handles but never request their write permission.
  for (const file of files) {
    const origin = origins.get(file)
    if (origin) await grantWrite(origin.handle)
  }
  const selected = new Map<File, Origin>()
  if (missing.length) {
    const message = '写入授权已完成，请再次点击“保存修改”选择新 Mask 的保存位置。'
    requireSaveGesture(message)
    try {
      if (missing.length === 1) {
        const handle = await pickers.showSaveFilePicker!({ suggestedName: basename(missing[0]!.name), types: [{ description: 'NIfTI Mask', accept: { 'application/octet-stream': ['.nii', '.nii.gz'] } }] })
        const current = await handle.getFile()
        selected.set(missing[0]!, { handle, size: current.size, lastModified: current.lastModified })
      } else {
        if (!pickers.showDirectoryPicker) throw directWriteUnavailable()
        const names = missing.map(file => basename(file.name))
        if (new Set(names.map(name => name.toLowerCase())).size !== names.length) throw new Error('多个新 Mask 同名，请先重命名后再保存。')
        const directory = await pickers.showDirectoryPicker({ id: 'pds-new-masks', mode: 'readwrite' })
        // Validate the entire selection before creating any empty destination.
        for (const name of names) {
          try { await directory.getFileHandle(name); throw new Error(`目标文件夹已有 ${name}。请选择空文件夹；已有源文件请通过“添加 Mask”重新打开。`) }
          catch (error) { if (!(error instanceof DOMException && error.name === 'NotFoundError')) throw error }
        }
        for (const file of missing) {
          const handle = await directory.getFileHandle(basename(file.name), { create: true }) as LocalFileHandle
          const current = await handle.getFile()
          selected.set(file, { handle, size: current.size, lastModified: current.lastModified })
        }
      }
    } catch (error) {
      if (error instanceof DOMException && error.name === 'SecurityError') throw new MaskSaveNeedsGesture(message)
      throw error
    }
  }
  const targets = files.map(file => { const origin = selected.get(file) || origins.get(file)!; return { file, handle: origin.handle, name: origin.handle.name } })
  const protectedImages = imageFiles.map(file => origins.get(file)?.handle).filter((handle): handle is LocalFileHandle => !!handle && /\.nii(?:\.gz)?$/i.test(handle.name))
  for (let index = 0; index < targets.length; index++) {
    const target = targets[index]!
    if (!/\.nii(?:\.gz)?$/i.test(target.name)) throw new Error('Mask 保存文件名必须以 .nii 或 .nii.gz 结尾')
    for (const image of protectedImages) if (await target.handle.isSameEntry(image)) throw new Error('Mask 不能覆盖原始影像，请选择独立的 Mask 文件')
    for (const other of targets.slice(0, index)) if (await target.handle.isSameEntry(other.handle)) throw new Error('两个 Mask 不能保存到同一个文件，请重新选择保存位置')
    if (await target.handle.queryPermission({ mode: 'readwrite' }) !== 'granted') throw new Error('未获得 Mask 文件写入权限，修改仍保留在工作区；请再次点击保存并允许写入')
    if (!selected.has(target.file)) await verifyMaskTarget(target)
  }
  // Do not remember rejected destinations (for example a source-image collision),
  // otherwise every later Save would reuse the invalid handle without a picker.
  for (const [file, origin] of selected) origins.set(file, origin)
  return targets
}
export async function verifyMaskTarget(target: MaskTarget) {
  const current = await target.handle.getFile(), origin = origins.get(target.file)!
  if (current.size !== origin.size || current.lastModified !== origin.lastModified) throw new Error(`${target.name} 已被其他程序修改。为避免覆盖这些修改，请重新打开此 Mask。`)
}
/** createWritable commits on close; failed/cancelled streams leave the source untouched. */
export async function writeMaskTarget(target: MaskTarget, mask: File, signal?: AbortSignal) {
  if (signal?.aborted) throw new DOMException('保存已取消', 'AbortError')
  await verifyMaskTarget(target)
  const writable = await target.handle.createWritable()
  try {
    const stream = /\.gz$/i.test(target.name) ? mask.stream().pipeThrough(new CompressionStream('gzip')) : mask.stream()
    await stream.pipeTo(writable, { signal })
  } catch (error) { await writable.abort().catch(() => {}); throw error }
  const current = await target.handle.getFile()
  origins.set(target.file, { handle: target.handle, size: current.size, lastModified: current.lastModified })
}
