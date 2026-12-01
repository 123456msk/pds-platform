import type { Vec3, VoxelChange } from './types'

type Delta = { index: number; before: number; after: number }
type OccupancyIndex = { axis: 0 | 1 | 2; dimensions: Vec3; additions: Int32Array; removals: Int32Array }
export interface SliceEditSnapshot { baseline: Map<number, number>; values: Map<number, number>; undo: Delta[][]; redo: Delta[][]; saved?: Map<number, number> }
/** Keep edits in global voxel indices without allocating a complete label volume. */
export class SliceEditHistory {
  private saved = new Map<number, number>()
  private baseline = new Map<number, number>()
  private values = new Map<number, number>()
  private stroke = new Map<number, Delta>()
  private undoStack: Delta[][] = []
  private redoStack: Delta[][] = []
  private labels?: Uint8Array
  private offset = 0
  private dirtyCount = 0
  private occupancy?: OccupancyIndex
  // Three sparse plane indexes at most; no full-volume label buffers or per-voxel objects.
  private planes = new Map<string, { axis: 0 | 1 | 2; dimensions: Vec3; slices: Map<number, number[]> }>()
  private planeIndex(index: number, dimensions: Vec3, axis: 0 | 1 | 2) {
    return axis === 0 ? index % dimensions[0] : axis === 1 ? Math.floor(index / dimensions[0]) % dimensions[1] : Math.floor(index / (dimensions[0] * dimensions[1]))
  }
  private indexValue(plane: { axis: 0 | 1 | 2; dimensions: Vec3; slices: Map<number, number[]> }, index: number) {
    const slice = this.planeIndex(index, plane.dimensions, plane.axis)
    let indices = plane.slices.get(slice)
    if (!indices) { indices = []; plane.slices.set(slice, indices) }
    indices.push(index)
  }
  bind(labels: Uint8Array, offset: number) {
    this.labels = labels; this.offset = offset
    for (const [index, value] of this.values) if (index >= offset && index < offset + labels.length) labels[index - offset] = value
  }
  private put(index: number, value: number) {
    const original = this.baseline.get(index), saved = this.saved.get(index) ?? original
    const previous = this.values.get(index) ?? original
    if (this.occupancy && saved !== undefined && previous !== undefined) {
      this.updateOccupancy(this.occupancy, index, saved, previous, value)
    }
    this.dirtyCount += Number(value !== saved) - Number(previous !== saved)
    if (!this.values.has(index)) for (const plane of this.planes.values()) this.indexValue(plane, index)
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
  /** Count foreground edits relative to the last save, without committing an active stroke. */
  occupancyChanges(dimensions: Vec3, axis: 0 | 1 | 2) {
    if (!this.occupancy || this.occupancy.axis !== axis || dimensions.some((n, i) => this.occupancy!.dimensions[i] !== n)) {
      this.occupancy = { axis, dimensions: [...dimensions], additions: new Int32Array(dimensions[axis]), removals: new Int32Array(dimensions[axis]) }
      for (const [index, value] of this.values) {
        const saved = this.saved.get(index) ?? this.baseline.get(index)!
        this.updateOccupancy(this.occupancy, index, saved, saved, value)
      }
    }
    return this.occupancy
  }
  private updateOccupancy(counts: OccupancyIndex, index: number, saved: number, before: number, after: number) {
    if (!!before === !!after) return
    const plane = this.planeIndex(index, counts.dimensions, counts.axis)
    if (saved) counts.removals[plane]! += after ? -1 : 1
    else counts.additions[plane]! += after ? 1 : -1
  }
  /** Visiting a slice costs its edited voxels, independent of edits on other slices. */
  *valuesForPlane(dimensions: Vec3, axis: 0 | 1 | 2, slice: number): IterableIterator<[number, number]> {
    const key = `${dimensions.join(':')}:${axis}`
    let plane = this.planes.get(key)
    if (!plane) {
      plane = { axis, dimensions: [...dimensions], slices: new Map() }
      for (const index of this.values.keys()) this.indexValue(plane, index)
      this.planes.set(key, plane)
      if (this.planes.size > 3) this.planes.delete(this.planes.keys().next().value!)
    }
    for (const index of plane.slices.get(slice) ?? []) yield [index, this.values.get(index)!]
  }
  get canUndo() { return this.stroke.size > 0 || this.undoStack.length > 0 }
  get canRedo() { return this.redoStack.length > 0 }
  snapshot(): SliceEditSnapshot { this.commit(); return { saved: new Map(this.saved), baseline: new Map(this.baseline), values: new Map(this.values), undo: this.undoStack.map(step => step.map(value => ({...value}))), redo: this.redoStack.map(step => step.map(value => ({...value}))) } }
  restore(snapshot: SliceEditSnapshot) { this.occupancy = undefined; this.saved = new Map(snapshot.saved); this.baseline = new Map(snapshot.baseline); this.values = new Map(snapshot.values); this.undoStack = snapshot.undo.map(step => step.map(value => ({...value}))); this.redoStack = snapshot.redo.map(step => step.map(value => ({...value}))); this.stroke.clear(); this.labels = undefined; this.planes.clear(); this.dirtyCount = 0; for (const [index, original] of this.baseline) if (this.values.get(index) !== (this.saved.get(index) ?? original)) this.dirtyCount++ }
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
  getUnsavedChanges(limit: number): VoxelChange[] | undefined {
    this.commit()
    if (this.dirtyCount > limit) return undefined
    const changes: VoxelChange[] = []
    if (!this.dirtyCount) return changes
    for (const [index, label] of this.values) {
      const saved = this.saved.get(index) ?? this.baseline.get(index)
      if (label !== saved) changes.push({ index, label })
    }
    return changes
  }
  get dirty() { return this.dirtyCount > 0 }
  markSaved(preserve = false) { this.occupancy = undefined; this.dirtyCount = 0; if (preserve) { this.commit(); this.saved = new Map(this.values); this.undoStack = []; this.redoStack = []; return } this.saved.clear(); this.baseline.clear(); this.values.clear(); this.stroke.clear(); this.undoStack = []; this.redoStack = []; this.planes.clear() }
}
