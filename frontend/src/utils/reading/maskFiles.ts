import { shallowRef, type ShallowRef } from 'vue'
import type { ReadingSource } from '../../api/reading'
import { randomId } from '../randomId'
import type { Vec3 } from './types'

const DIRECTORY_PREFIX = 'pds-reading-mask-work-v1-'
export const MASK_WORK_DIRECTORY = DIRECTORY_PREFIX + randomId()
export interface MaskMovePreview { ids: string[]; delta: Vec3; axis: 0 | 1 | 2; origin?: 'numeric' }
interface Operation { before: Map<string, File>; after: Map<string, File>; beforeVersion: number; afterVersion: number; undo(): void; redo(): void; memoryBytes: number }
interface State { savedFiles: Map<string, File>; files: Map<string, File>; revision: ShallowRef<number>; preview: ShallowRef<MaskMovePreview | null>; busy: ShallowRef<boolean>; lifecycle: AbortController; version: number; savedVersion: number; undo: Operation[]; redo: Operation[] }
const states = new Map<string, State>(), diskFiles = new Map<File, { sourceId: string; path: string }>()
const leases = new Set<File>()
// A tab owns its directory until it closes. Cleanup can never remove another live tab's files.
const workspaceReady = new Promise<void>(resolve => {
  if (!navigator.locks) { resolve(); return }
  void navigator.locks.request(MASK_WORK_DIRECTORY, async () => {
    resolve()
    await new Promise<void>(release => window.addEventListener('pagehide', event => { if (!event.persisted) release() }))
  }).catch(() => resolve())
})
export function ensureMaskWorkspace() { return workspaceReady }
let serial = 0, cleanupTimer: ReturnType<typeof setTimeout> | undefined
export function maskFileState(id: string) {
  let state = states.get(id)
  if (!state) { state = { savedFiles: new Map(), files: new Map(), revision: shallowRef(0), preview: shallowRef(null), busy: shallowRef(false), lifecycle: new AbortController(), version: 0, savedVersion: 0, undo: [], redo: [] }; states.set(id, state) }
  return state
}
export function maskWorkingSource(source: ReadingSource): ReadingSource {
  const files = states.get(source.id)?.files
  if (!files?.size) return source
  return { ...source, masks: source.masks.map(mask => files.has(mask.id || mask.zone) ? { ...mask, file: files.get(mask.id || mask.zone)!, url: '' } : mask) }
}
export function hasMaskWorkingFiles(id: string) { return Boolean(states.get(id)?.files.size) }
export function workingMaskDirty(id: string) { const state = states.get(id); return !!state && state.version !== state.savedVersion }
export function isMaskFileStateCurrent(id: string, state: State) { return states.get(id) === state && !state.lifecycle.signal.aborted }
export function registerMaskWorkFile(sourceId: string, file: File, path: string) { diskFiles.set(file, {sourceId, path}); leases.add(file) }
export function releaseMaskWorkFiles(files: File[]) { for (const file of files) leases.delete(file); scheduleCleanup() }
export function commitMaskFileOperation(id: string, files: Map<string, File>, callbacks: {undo():void;redo():void;memoryBytes:number}) {
  const state = maskFileState(id)
  const operation: Operation = { before: new Map(state.files), after: new Map([...state.files, ...files]), beforeVersion: state.version, afterVersion: ++serial, ...callbacks }
  state.files = operation.after; state.version = operation.afterVersion; state.undo.push(operation); state.redo = []; state.preview.value = null
  while (state.undo.length > 1 && (state.undo.length > 8 || state.undo.reduce((sum, value) => sum + value.memoryBytes, 0) > 48 * 1024 * 1024)) state.undo.shift()
  operation.redo(); state.revision.value++; scheduleCleanup()
}
export function undoMaskFileOperation(id: string) {
  const state = maskFileState(id), operation = state.undo.pop()
  if (!operation) return false
  state.files = new Map(operation.before); state.version = operation.beforeVersion; operation.undo(); state.redo.push(operation); state.revision.value++; return true
}
export function redoMaskFileOperation(id: string) {
  const state = maskFileState(id), operation = state.redo.pop()
  if (!operation) return false
  state.files = new Map(operation.after); state.version = operation.afterVersion; operation.redo(); state.undo.push(operation); state.revision.value++; return true
}
export function branchMaskFileHistory(id: string) { const state = states.get(id); if (state?.redo.length) { state.redo = []; scheduleCleanup() } }
export function markMaskFilesSaved(id: string) { const state = states.get(id); if (state) { state.savedFiles = new Map(state.files); state.savedVersion = state.version; state.undo = []; state.redo = []; scheduleCleanup() } }
/** Keep an OPFS baseline before overwriting external files, whose older File snapshots can expire. */
export function stageBakedLocalMasks(id: string, files: Map<string, File>) {
  const state = maskFileState(id)
  state.files = new Map([...state.files, ...files]); state.version = ++serial
  state.undo = []; state.redo = []; state.preview.value = null; state.revision.value++; scheduleCleanup()
}
/** A partial multi-file save must still be reloadable after discarding the remaining changes. */
export function markLocalMaskFileWritten(id: string, maskId: string, file: File) {
  maskFileState(id).savedFiles.set(maskId, file)
}
export function discardMaskFiles(id: string) { const state = states.get(id); if (state) { state.files = new Map(state.savedFiles); state.undo = []; state.redo = []; state.version = state.savedVersion; state.preview.value = null; state.revision.value++; scheduleCleanup() } }
export function clearMaskFileState(id?: string) { if (id) { states.get(id)?.lifecycle.abort(); states.delete(id) } else { for (const state of states.values()) state.lifecycle.abort(); states.clear() } scheduleCleanup() }
function scheduleCleanup() { if (cleanupTimer) clearTimeout(cleanupTimer); cleanupTimer = setTimeout(() => { cleanupTimer = undefined; void cleanupUnusedMaskFiles() }, 1000) }
async function cleanupUnusedMaskFiles() {
  if (!navigator.storage?.getDirectory) return
  const isUsed = (file: File) => leases.has(file) || [...states.values()].some(state => [...state.savedFiles.values(), ...state.files.values(), ...[...state.undo, ...state.redo].flatMap(operation => [...operation.before.values(), ...operation.after.values()])].includes(file))
  try {
    await workspaceReady
    const directory = await (await navigator.storage.getDirectory()).getDirectoryHandle(MASK_WORK_DIRECTORY, {create:true})
    for (const [file, {path}] of diskFiles) if (!isUsed(file)) { try { await directory.removeEntry(path); diskFiles.delete(file) } catch { /* A concurrent File lease can delay reclamation. */ } }
  } catch { /* Browser shutdown or unavailable storage; stale cleanup runs on the next visit. */ }
}
export async function cleanupStaleMaskWorkFiles() {
  if (!navigator.storage?.getDirectory || !navigator.locks) return
  try {
    await workspaceReady
    const root = await navigator.storage.getDirectory()
    for await (const [name, handle] of (root as FileSystemDirectoryHandle & {entries():AsyncIterableIterator<[string,FileSystemHandle]>}).entries()) {
      if (handle.kind !== 'directory' || !name.startsWith(DIRECTORY_PREFIX) || name === MASK_WORK_DIRECTORY) continue
      await navigator.locks.request(name, { ifAvailable: true }, async lock => {
        if (!lock) return
        const directory = handle as FileSystemDirectoryHandle
        for await (const entry of (directory as FileSystemDirectoryHandle & {values():AsyncIterableIterator<FileSystemHandle>}).values()) if (entry.kind === 'file' && Date.now() - (await (entry as FileSystemFileHandle).getFile()).lastModified < 12 * 60 * 60 * 1000) return
        await root.removeEntry(name, { recursive: true })
      })
    }
  } catch { /* Optional abandoned-file cleanup. */ }
}
