import type { ProstateSliceRange } from '../../api/reading'

interface Component { parent?: Component; size: number; first: number; start: number; end: number }
interface Run { left: number; right: number; component: Component }

function root(component: Component): Component {
  while (component.parent) {
    if (component.parent.parent) component.parent = component.parent.parent
    component = component.parent
  }
  return component
}

/** Scan translated WG slices in native Z/Y/X order. Overlapping X runs in adjacent
 * rows or planes are exactly the six-connected neighbours used by segmentation. */
export class MovedGlandExtent {
  private previous: Run[][] = []
  private best?: Component
  private start = Infinity
  private end = -1

  constructor(private axis: 0 | 1 | 2, private count: number, private largest: boolean) {}

  add(pixels: Uint8Array, width: number, z: number) {
    const rows: Run[][] = []
    for (let y = 0; y < pixels.length / width; y++) {
      const row: Run[] = []
      const neighbours = [rows[y - 1] ?? [], this.previous[y] ?? []]
      const offsets = [0, 0]
      for (let x = 0; x < width; x++) {
        if (!pixels[y * width + x]) continue
        const left = x
        while (x + 1 < width && pixels[y * width + x + 1]) x++
        const start = this.axis === 0 ? left : this.axis === 1 ? y : z
        const end = this.axis === 0 ? x : start
        this.start = Math.min(this.start, start)
        this.end = Math.max(this.end, end)
        if (!this.largest) continue
        let group: Component = { size: x - left + 1, first: z * pixels.length + y * width + left, start, end }
        for (const [n, runs] of neighbours.entries()) {
          let i = offsets[n]!
          while (i < runs.length && runs[i]!.right < left) i++
          offsets[n] = i
          for (; i < runs.length && runs[i]!.left <= x; i++) {
            let other = root(runs[i]!.component)
            if (group === other) continue
            if (other.size > group.size) [group, other] = [other, group]
            other.parent = group
            group.size += other.size
            group.first = Math.min(group.first, other.first)
            group.start = Math.min(group.start, other.start)
            group.end = Math.max(group.end, other.end)
          }
        }
        row.push({ left, right: x, component: group })
        const best = this.best && root(this.best)
        this.best = !best || group.size > best.size || (group.size === best.size && group.first < best.first) ? group : best
      }
      rows.push(row)
    }
    this.previous = rows
  }

  result(): ProstateSliceRange {
    const component = this.best && root(this.best)
    const start = component?.start ?? this.start, end = component?.end ?? this.end
    return { axis: this.axis, count: this.count, range: end < 0 ? null : { start, end } }
  }
}
