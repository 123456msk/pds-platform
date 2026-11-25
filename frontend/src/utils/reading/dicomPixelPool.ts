import type { DicomPixelRequest, DicomPixelResponse, DicomPixels } from './dicomPixelTypes'
import { randomId } from '../randomId'

type Task = { file: File; frame: number; syntax: string; signal: AbortSignal; resolve: (result: DicomPixels) => void; reject: (error: unknown) => void; abort: () => void; done: boolean }
type Slot = { worker: Worker; source?: File; current?: Task; id?: number }
const slots: Slot[] = [], queue: Task[] = [], sourceIds = new WeakMap<File, string>()
let nextId = 0, releasing = false
const aborted = () => new DOMException('Cancelled', 'AbortError')
function remove(slot: Slot) { slot.worker.terminate(); const index = slots.indexOf(slot); if (index >= 0) slots.splice(index, 1) }
function finish(slot: Slot, response: DicomPixelResponse) {
  const task = slot.current
  if (!task || response.id !== slot.id) return
  slot.current = undefined; task.done = true; task.signal.removeEventListener('abort', task.abort)
  if (task.signal.aborted) task.reject(aborted())
  else if (response.error || !response.result) task.reject(new Error(response.error || 'DICOM 解码没有返回像素'))
  else task.resolve(response.result)
  pump()
}
function create(): Slot {
  const slot: Slot = { worker: new Worker(new URL('./dicomPixel.worker.ts', import.meta.url), { type: 'module' }) }
  slot.worker.onmessage = event => finish(slot, event.data)
  slot.worker.onerror = event => { const id = slot.id; remove(slot); if (id !== undefined) finish(slot, { id, error: event.message || 'DICOM 解码进程异常' }); else pump() }
  slots.push(slot); return slot
}
function pump() {
  while (queue.length) {
    const slot = slots.find(value => !value.current) || (slots.length < 2 ? create() : undefined)
    if (!slot) return
    const task = queue.shift()!
    if (task.done || task.signal.aborted) continue
    slot.current = task; slot.id = ++nextId
    if (!sourceIds.has(task.file)) sourceIds.set(task.file, randomId())
    const request: DicomPixelRequest = { id: slot.id, source: sourceIds.get(task.file)!, frame: task.frame, syntax: task.syntax,
      file: slot.source === task.file ? undefined : task.file }
    slot.source = task.file
    try { slot.worker.postMessage(request) }
    catch (error) { finish(slot, { id: slot.id, error: (error as Error).message }) }
  }
  if (releasing) for (const slot of [...slots]) if (!slot.current) remove(slot)
}
/** A maximum of two instances decode concurrently, entirely outside the UI thread. */
export function decodeDicomPixels(file: File, frame: number, syntax: string, signal: AbortSignal): Promise<DicomPixels> {
  if (signal.aborted) return Promise.reject(aborted())
  releasing = false
  return new Promise((resolve, reject) => {
    const task: Task = { file, frame, syntax, signal, resolve, reject, done: false, abort: () => {
      if (task.done) return
      task.done = true; signal.removeEventListener('abort', task.abort)
      const index = queue.indexOf(task); if (index >= 0) queue.splice(index, 1)
      const slot = slots.find(value => value.current === task); if (slot) remove(slot)
      reject(aborted()); pump()
    } }
    signal.addEventListener('abort', task.abort, { once: true }); queue.push(task); pump()
  })
}
export function releaseDicomPixelWorkers() { releasing = true; pump() }
