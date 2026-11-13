import type { VoxelChange } from './types'

type Delta = { index: number; before: number; after: number }
export interface SliceEditSnapshot { baseline: Map<number, number>; values: Map<number, number>; undo: Delta[][]; redo: Delta[][] }
/** Keep edits in global voxel indices without allocating a complete label volume. */
export class SliceEditHistory {
  private baseline = new Map<number, number>()
  private values = new Map<number, number>()
  private stroke = new Map<number, Delta>()
  private undoStack: Delta[][] = []
  private redoStack: Delta[][] = []
  private labels?: Uint8Array
  private offset = 0
  bind(labels: Uint8Array, offset: number) {
    this.labels = labels; this.offset = offset
    for (const [index, value] of this.values) if (index >= offset && index < offset + labels.length) labels[index - offset] = value
  }
  private put(index: number, value: number) {
    this.values.set(index, value)
    if (this.labels && index >= this.offset && index < this.offset + this.labels.length) this.labels[index - this.offset] = value
  }
  write(localIndex: number, value: number) {
    if (!this.labels || localIndex < 0 || localIndex >= this.labels.length) return
    const index = this.offset + localIndex, before = this.labels[localIndex]
    this.writeGlobal(index, before, value)
  }
  writeGlobal(index: number, before: number, value: number) {
    if (before === value) return
    if (!this.baseline.has(index)) this.baseline.set(index, before)
    const delta = this.stroke.get(index)
    if (delta) delta.after = value
    else this.stroke.set(index, { index, before, after: value })
    this.put(index, value)
  }
  get valuesForDisplay() { return this.values.entries() }
  get canUndo() { return this.stroke.size > 0 || this.undoStack.length > 0 }
  get canRedo() { return this.redoStack.length > 0 }
  snapshot(): SliceEditSnapshot { this.commit(); return { baseline: new Map(this.baseline), values: new Map(this.values), undo: this.undoStack.map(step => step.map(value => ({...value}))), redo: this.redoStack.map(step => step.map(value => ({...value}))) } }
  restore(snapshot: SliceEditSnapshot) { this.baseline = new Map(snapshot.baseline); this.values = new Map(snapshot.values); this.undoStack = snapshot.undo.map(step => step.map(value => ({...value}))); this.redoStack = snapshot.redo.map(step => step.map(value => ({...value}))); this.stroke.clear(); this.labels = undefined }
  commit() {
    const deltas = [...this.stroke.values()].filter(delta => delta.before !== delta.after)
    this.stroke.clear()
    if (!deltas.length) return
    this.undoStack.push(deltas); this.redoStack = []
    while (this.undoStack.length > 60) this.undoStack.shift()
  }
  undo() {
    this.commit()
    const deltas = this.undoStack.pop()
    if (!deltas) return
    for (const delta of deltas) this.put(delta.index, delta.before)
    this.redoStack.push(deltas)
  }
  redo() {
    const deltas = this.redoStack.pop()
    if (!deltas) return
    for (const delta of deltas) this.put(delta.index, delta.after)
    this.undoStack.push(deltas)
  }
  getChanges(): VoxelChange[] {
    this.commit()
    return [...this.baseline].filter(([index, original]) => this.values.get(index) !== original)
      .map(([index]) => ({ index, label: this.values.get(index)! })).sort((a, b) => a.index - b.index)
  }
  get dirty() { for (const [index, original] of this.baseline) if (this.values.get(index) !== original) return true; return false }
  markSaved() { this.baseline.clear(); this.values.clear(); this.stroke.clear(); this.undoStack = []; this.redoStack = [] }
}
