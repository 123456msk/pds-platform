export type NativeAxis = 0 | 1 | 2
export type AnatomicalAxes = [NativeAxis, NativeAxis, NativeAxis]

/** Match NiBabel io_orientation's full-rank 3D axis assignment; never reorder pixels. */
export function anatomicalAxes(direction: readonly number[]): AnatomicalAxes {
  if (direction.length !== 9 || direction.some(value => !Number.isFinite(value))) throw new Error('影像方向矩阵无效')
  const spacing = [0, 1, 2].map(axis => Math.hypot(...direction.slice(axis * 3, axis * 3 + 3)))
  if (spacing.some(value => value < 1e-12)) throw new Error('影像方向矩阵不可逆')
  let rotation = [0, 1, 2].map(row => [0, 1, 2].map(column => direction[column * 3 + row]! / spacing[column]!))
  // The reader already rejects shear. A tiny polar decomposition also removes
  // header rounding error, matching NiBabel's SVD without loading a matrix library.
  for (let iteration = 0; iteration < 12; iteration++) {
    const [a, b, c] = rotation[0]!, [d, e, f] = rotation[1]!, [g, h, i] = rotation[2]!
    const determinant = a! * (e! * i! - f! * h!) - b! * (d! * i! - f! * g!) + c! * (d! * h! - e! * g!)
    if (Math.abs(determinant) < 1e-12) throw new Error('影像方向矩阵不可逆')
    const cofactor = [[e! * i! - f! * h!, f! * g! - d! * i!, d! * h! - e! * g!],
      [c! * h! - b! * i!, a! * i! - c! * g!, b! * g! - a! * h!],
      [b! * f! - c! * e!, c! * d! - a! * f!, a! * e! - b! * d!]]
    const next = rotation.map((row, r) => row.map((value, column) => (value + cofactor[r]![column]! / determinant) / 2))
    const change = Math.max(...next.flatMap((row, r) => row.map((value, column) => Math.abs(value - rotation[r]![column]!))))
    rotation = next
    if (change < 1e-12) break
  }
  const strength = [0, 1, 2].map(column => Math.max(...rotation.map(row => row[column]! ** 2)))
  const inputs = [0, 1, 2].sort((a, b) => strength[b]! - strength[a]! || a - b)
  const axes: AnatomicalAxes = [0, 1, 2]
  for (const input of inputs) {
    const column = rotation.map(row => Math.abs(row[input]!)), physical = column.indexOf(Math.max(...column))
    axes[physical] = input as NativeAxis
    rotation[physical]!.fill(0)
  }
  return axes
}
