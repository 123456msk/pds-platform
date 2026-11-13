/** One original-byte brick layout serves both orthogonal planes; no whole frame lives in RAM. */
export const ORTHOGONAL_DIRECTORY_SUFFIX = '.planes'
const INDEX_BUDGET_BYTES = 2 * 1024 * 1024 * 1024
const TILE_BYTES = 16 * 1024 * 1024
const BRICK_CACHE_BYTES = 48 * 1024 * 1024
const VERSION = 3
type Dimensions = [number, number, number]
type SyncWriter = { write(bytes: ArrayBufferView, options: { at: number }): number; read(bytes: ArrayBufferView, options: { at: number }): number; truncate(size: number): void; flush(): void; close(): void }
type SyncFileHandle = FileSystemFileHandle & { createSyncAccessHandle(options?: { mode: 'read-only' }): Promise<SyncWriter> }
type Metadata = { version: number; size: number; updated: number }
type Index = { owner: string; name: string; size: number; updated: number; incomplete: boolean }
export type OrthogonalFrame = { file: File; offset: number; dimensions: Dimensions; bytesPerVoxel: number; frameIndex: number }
const bricks = new Map<string, ArrayBuffer>()
let brickCacheBytes = 0
const unavailable = new Set<string>()
const entries = (root: FileSystemDirectoryHandle) => (root as FileSystemDirectoryHandle & { entries(): AsyncIterableIterator<[string, FileSystemHandle]> }).entries()
async function ignoreMissing(root: FileSystemDirectoryHandle, name: string) {
  try { await root.removeEntry(name) } catch (error) { if (!(error instanceof DOMException && error.name === 'NotFoundError')) throw error }
}
async function exclusive<T>(name: string, action: () => Promise<T>) {
  return navigator.locks ? navigator.locks.request(name, { mode: 'exclusive' }, action) : action()
}
async function completion(root: FileSystemDirectoryHandle, name: string, size: number): Promise<File | undefined> {
  try {
    const meta = JSON.parse(await (await (await root.getFileHandle(`${name}.json`)).getFile()).text()) as Metadata
    const file = await (await root.getFileHandle(`${name}.raw`)).getFile()
    if (meta.version === VERSION && meta.size === size && file.size === size) return file
  } catch { /* Missing/incomplete layouts are rebuilt under the source's index lock. */ }
}
async function writeMetadata(root: FileSystemDirectoryHandle, name: string, size: number) {
  const output = await (await root.getFileHandle(`${name}.json`, { create: true })).createWritable()
  try { await output.write(JSON.stringify({ version: VERSION, size, updated: Date.now() })); await output.close() }
  catch (error) { await output.abort().catch(() => undefined); throw error }
}
async function indexes(root: FileSystemDirectoryHandle): Promise<Index[]> {
  const result: Index[] = []
  for await (const [owner, handle] of entries(root)) {
    if (!/^[a-f0-9]{64}\.planes$/.test(owner) || handle.kind !== 'directory') continue
    for await (const [name, child] of entries(handle as FileSystemDirectoryHandle)) {
      if (!/^\d+\.raw$/.test(name) || child.kind !== 'file') continue
      try {
        const raw = await (child as FileSystemFileHandle).getFile(), stem = name.slice(0, -4)
        let meta: Metadata | undefined
        try { meta = JSON.parse(await (await (await (handle as FileSystemDirectoryHandle).getFileHandle(`${stem}.json`)).getFile()).text()) as Metadata } catch { /* Count unfinished reservations too. */ }
        const complete = meta?.version === VERSION && meta.size === raw.size
        result.push({ owner, name: stem, size: raw.size, updated: complete ? meta!.updated : 0, incomplete: !complete })
      } catch { /* A concurrently closed source has no remaining reservation. */ }
    }
  }
  return result
}
/** Builders reserve globally before taking an index lock; readers never take the budget lock. */
async function reserve(root: FileSystemDirectoryHandle, requested: number) {
  const previous = (await indexes(root)).sort((a, b) => a.updated - b.updated)
  let total = previous.reduce((sum, item) => sum + item.size, 0)
  for (const old of previous) {
    if (!old.incomplete && total + requested <= INDEX_BUDGET_BYTES) break
    await exclusive(`pds-reading-index:${old.owner.slice(0, -ORTHOGONAL_DIRECTORY_SUFFIX.length)}`, async () => {
      try {
        const folder = await root.getDirectoryHandle(old.owner)
        await ignoreMissing(folder, `${old.name}.json`); await ignoreMissing(folder, `${old.name}.raw`)
        let populated = false
        for await (const _ of entries(folder)) { populated = true; break }
        if (!populated) await root.removeEntry(old.owner)
      }
      catch (error) { if (!(error instanceof DOMException && error.name === 'NotFoundError')) throw error }
    })
    total -= old.size
  }
}
function layout(info: OrthogonalFrame) {
  const brick: Dimensions = [Math.min(32, info.dimensions[0]), Math.min(32, info.dimensions[1]), Math.min(32, info.dimensions[2])]
  // Keep the bricks touched by a whole orthogonal plane resident. The old 64-wide
  // layout required ~56 MiB for a 440×440×495 float32 PET plane, exceeding the
  // 48 MiB LRU: every adjacent slice evicted and reread the same bricks.
  const workingSet = (axis: 0 | 1) => info.dimensions.reduce((n, size, dimension) => dimension === axis ? n : n * Math.ceil(size / brick[dimension]), 1) * brick.reduce((n, size) => n * size, info.bytesPerVoxel)
  for (const axis of [0, 1] as const) while (brick[axis] > 1 && workingSet(axis) > BRICK_CACHE_BYTES * .95) brick[axis] = Math.max(1, Math.floor(brick[axis] / 2))
  const grid = info.dimensions.map((size, axis) => Math.ceil(size / brick[axis])) as Dimensions
  const brickBytes = brick.reduce((a, b) => a * b, 1) * info.bytesPerVoxel
  return { brick, grid, brickBytes, size: grid.reduce((a, b) => a * b, 1) * brickBytes }
}
async function build(folder: FileSystemDirectoryHandle, name: string, info: OrthogonalFrame) {
  const [nx, ny, nz] = info.dimensions, bpp = info.bytesPerVoxel, { brick: [bx, by, bz], grid, brickBytes, size } = layout(info)
  const sourceStart = info.offset + info.frameIndex * nx * ny * nz * bpp
  const fileHandle = await folder.getFileHandle(`${name}.raw`, { create: true }) as SyncFileHandle
  if (!fileHandle.createSyncAccessHandle) throw new Error('当前浏览器不支持正交切片磁盘索引')
  let writer: SyncWriter | undefined
  await ignoreMissing(folder, `${name}.json`)
  try {
    writer = await fileHandle.createSyncAccessHandle(); writer.truncate(size)
    const slabBytes = nx * ny * bpp, batch = Math.max(1, Math.min(bz, Math.floor(TILE_BYTES / slabBytes)))
    // Raw integer words preserve every byte, including endian order and float64/NaN bit patterns.
    const Word = bpp === 1 ? Uint8Array : bpp === 2 ? Uint16Array : Uint32Array
    const wordsPerVoxel = bpp / Word.BYTES_PER_ELEMENT, rowWords = bx * wordsPerVoxel
    for (let z0 = 0; z0 < nz;) {
      const zCount = Math.min(batch, bz - z0 % bz, nz - z0)
      const input = new Word(await info.file.slice(sourceStart + z0 * slabBytes, sourceStart + (z0 + zCount) * slabBytes).arrayBuffer())
      const output = new Word(bx * by * zCount * wordsPerVoxel)
      for (let gy = 0; gy < grid[1]; gy++) for (let gx = 0; gx < grid[0]; gx++) {
        output.fill(0)
        const x0 = gx * bx, y0 = gy * by, width = Math.min(bx, nx - x0), height = Math.min(by, ny - y0)
        for (let z = 0; z < zCount; z++) for (let y = 0; y < height; y++) {
          const start = (x0 + nx * (y0 + y + ny * z)) * wordsPerVoxel
          output.set(input.subarray(start, start + width * wordsPerVoxel), (y + by * z) * rowWords)
        }
        const brickIndex = gx + grid[0] * (gy + grid[1] * Math.floor(z0 / bz))
        const bytes = new Uint8Array(output.buffer), at = brickIndex * brickBytes + z0 % bz * bx * by * bpp
        let written = 0
        while (written < bytes.byteLength) {
          const count = writer.write(bytes.subarray(written), { at: at + written })
          if (!count) throw new Error('正交切片索引写入失败')
          written += count
        }
      }
      z0 += zCount
      await new Promise<void>(resolve => setTimeout(resolve, 0))
    }
    writer.flush(); writer.close(); writer = undefined
    await writeMetadata(folder, name, size)
  } catch (error) {
    writer?.close()
    await ignoreMissing(folder, `${name}.json`).catch(() => undefined)
    await ignoreMissing(folder, `${name}.raw`).catch(() => undefined)
    throw error
  }
}
async function cachedBrick(file: File, key: string, offset: number, size: number, reader?: SyncWriter) {
  let data = bricks.get(key)
  if (!data) {
    if(reader){
      data=new ArrayBuffer(size);const bytes=new Uint8Array(data);let read=0
      while(read<size){const count=reader.read(bytes.subarray(read),{at:offset+read});if(!count)throw new Error('正交切片索引不完整');read+=count}
    }else data = await file.slice(offset, offset + size).arrayBuffer()
    // A cache hit moves its LRU position without a linear scan of all buffers.
    brickCacheBytes += data.byteLength
  }
  bricks.delete(key); bricks.set(key, data)
  for (const [oldKey, old] of bricks) { if (brickCacheBytes <= BRICK_CACHE_BYTES) break; brickCacheBytes -= old.byteLength; bricks.delete(oldKey) }
  return data
}
async function plane(file: File, owner: string, info: OrthogonalFrame, axis: 0 | 1, slice: number, reader?: SyncWriter) {
  const { brick: [bx, by, bz], grid, brickBytes } = layout(info), [nx, ny, nz] = info.dimensions, bpp = info.bytesPerVoxel
  const Word = bpp === 1 ? Uint8Array : bpp === 2 ? Uint16Array : Uint32Array, wpv = bpp / Word.BYTES_PER_ELEMENT
  const output = new Word((axis === 0 ? ny : nx) * nz * wpv)
  const gx0 = axis === 0 ? Math.floor(slice / bx) : 0, gxEnd = axis === 0 ? gx0 + 1 : grid[0]
  const gy0 = axis === 1 ? Math.floor(slice / by) : 0, gyEnd = axis === 1 ? gy0 + 1 : grid[1]
  const requests: { index: number; gx: number; gy: number; gz: number }[] = []
  for (let gz = 0; gz < grid[2]; gz++) for (let gy = gy0; gy < gyEnd; gy++) for (let gx = gx0; gx < gxEnd; gx++) requests.push({ index: gx + grid[0] * (gy + grid[1] * gz), gx, gy, gz })
  for (let base = 0; base < requests.length; base += 16) {
    const group = requests.slice(base, base + 16)
    const buffers = await Promise.all(group.map(item => cachedBrick(file, `${owner}:${info.frameIndex}:${item.index}`, item.index * brickBytes, brickBytes, reader)))
    for (let i = 0; i < group.length; i++) {
      const { gx, gy, gz } = group[i], input = new Word(buffers[i]), width = Math.min(bx, nx - gx * bx), height = Math.min(by, ny - gy * by), depth = Math.min(bz, nz - gz * bz)
      if (axis === 1) for (let z = 0; z < depth; z++) {
        const start = bx * (slice % by + by * z) * wpv
        output.set(input.subarray(start, start + width * wpv), (gx * bx + nx * (gz * bz + z)) * wpv)
      }
      else for (let z = 0; z < depth; z++) for (let y = 0; y < height; y++) {
        const start = (slice % bx + bx * (y + by * z)) * wpv, end = (gy * by + y + ny * (gz * bz + z)) * wpv
        output[end] = input[start]; if (wpv === 2) output[end + 1] = input[start + 1]
      }
    }
  }
  return output.buffer
}

/** Failure is an optimization miss: callers continue with the regular original-pixel reader. */
export async function readOrthogonalPlane(root: FileSystemDirectoryHandle, owner: string, info: OrthogonalFrame, axis: 0 | 1, slice: number, reportSize?: (size: number) => void): Promise<{ bytes: ArrayBuffer; size: number } | undefined> {
  const { size } = layout(info), name = String(info.frameIndex), ownerName = owner + ORTHOGONAL_DIRECTORY_SUFFIX, lock = `pds-reading-index:${owner}`
  if (unavailable.has(`${owner}:${name}`) || size > INDEX_BUDGET_BYTES || info.dimensions[0] * info.dimensions[1] * info.bytesPerVoxel > TILE_BYTES) return undefined
  const read = async () => {
    const folder = await root.getDirectoryHandle(ownerName, { create: true }), file = await completion(folder, name, size)
    if (!file) return undefined
    const metadataFile = await (await folder.getFileHandle(`${name}.json`)).getFile()
    if (Date.now() - metadataFile.lastModified > 60000) await writeMetadata(folder, name, size)
    let reader:SyncWriter|undefined
    try{
      const handle=await folder.getFileHandle(`${name}.raw`) as SyncFileHandle
      if(handle.createSyncAccessHandle)try{reader=await handle.createSyncAccessHandle({mode:'read-only'})}catch{/* File.slice remains available on older browsers. */}
      return { bytes: await plane(file, owner, info, axis, slice, reader), size: await ownedSize(folder) }
    }finally{reader?.close()}
  }
  try {
    const hit = await exclusive(lock, read)
    if (hit) return hit
    return await exclusive('pds-reading:orthogonal-budget', async () => {
      const reused = await exclusive(lock, read)
      if (reused) return reused
      await reserve(root, size)
      return exclusive(lock, async () => {
        const folder = await root.getDirectoryHandle(ownerName, { create: true })
        reportSize?.(await ownedSize(folder) + size)
        try { await build(folder, name, info); return (await read())! }
        finally { reportSize?.(await ownedSize(folder)) }
      })
    })
  } catch {
    unavailable.add(`${owner}:${name}`)
    return undefined
  }
}
async function ownedSize(folder: FileSystemDirectoryHandle) {
  let total = 0
  for await (const [name, handle] of entries(folder)) if (name.endsWith('.raw') && handle.kind === 'file') total += (await (handle as FileSystemFileHandle).getFile()).size
  return total
}
