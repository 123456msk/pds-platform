// ZIP STORE + ZIP64 (PKWARE APPNOTE). Blob parts reference the original files;
// image bytes are read in bounded chunks for CRC, never concatenated in JS memory.
const crcTable = new Uint32Array(256)
for (let n = 0; n < 256; n++) {
  let value = n
  for (let k = 0; k < 8; k++) value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1
  crcTable[n] = value >>> 0
}
function header(length: number) { return new DataView(new ArrayBuffer(length)) }
function u16(h: DataView, offset: number, value: number) { h.setUint16(offset, value, true) }
function u32(h: DataView, offset: number, value: number) { h.setUint32(offset, value, true) }
function u64(h: DataView, offset: number, value: bigint) { h.setBigUint64(offset, value, true) }

export async function createDicomZip(files: File[], progress: (count: number) => void = () => {}) {
  const parts: BlobPart[] = [], central: BlobPart[] = []
  let offset = 0n, centralSize = 0n
  for (const [index, file] of files.entries()) {
    // An index makes duplicate basenames safe; retain the folder structure for traceability.
    const path = (file.webkitRelativePath || file.name).replaceAll('\\', '/').split('/')
    if (path.some(p => !p || p === '..' || p === '.' || p.includes(':') || p.includes('\0'))) throw new Error('文件路径不安全')
    const name = new TextEncoder().encode(`${String(index + 1).padStart(6, '0')}/${path.join('/')}`)
    if (name.length > 65535) throw new Error('影像文件路径过长')
    let crc = 0xffffffff
    const reader = file.stream().getReader()
    try {
      while (true) {
        const chunk = await reader.read()
        if (chunk.done) break
        for (const byte of chunk.value) crc = crcTable[(crc ^ byte) & 255] ^ (crc >>> 8)
      }
    } finally { reader.releaseLock() }
    crc = (crc ^ 0xffffffff) >>> 0
    const size = BigInt(file.size)
    const local = header(30), extra = header(20)
    u32(local, 0, 0x04034b50); u16(local, 4, 45); u16(local, 6, 0x800)
    u16(local, 12, 33); u32(local, 14, crc)
    u32(local, 18, 0xffffffff); u32(local, 22, 0xffffffff)
    u16(local, 26, name.length); u16(local, 28, 20)
    u16(extra, 0, 1); u16(extra, 2, 16); u64(extra, 4, size); u64(extra, 12, size)
    parts.push(local.buffer, name.buffer, extra.buffer, file)
    const directory = header(46), directoryExtra = header(28)
    u32(directory, 0, 0x02014b50); u16(directory, 4, 45); u16(directory, 6, 45)
    u16(directory, 8, 0x800); u16(directory, 14, 33); u32(directory, 16, crc)
    u32(directory, 20, 0xffffffff); u32(directory, 24, 0xffffffff)
    u16(directory, 28, name.length); u16(directory, 30, 28); u32(directory, 42, 0xffffffff)
    u16(directoryExtra, 0, 1); u16(directoryExtra, 2, 24)
    u64(directoryExtra, 4, size); u64(directoryExtra, 12, size); u64(directoryExtra, 20, offset)
    central.push(directory.buffer, name.buffer, directoryExtra.buffer)
    centralSize += BigInt(46 + name.length + 28)
    offset += BigInt(30 + name.length + 20) + size
    progress(index + 1)
  }
  const end64 = header(56), locator = header(20), end = header(22), count = BigInt(files.length)
  u32(end64, 0, 0x06064b50); u64(end64, 4, 44n); u16(end64, 12, 45); u16(end64, 14, 45)
  u64(end64, 24, count); u64(end64, 32, count); u64(end64, 40, centralSize); u64(end64, 48, offset)
  u32(locator, 0, 0x07064b50); u64(locator, 8, offset + centralSize); u32(locator, 16, 1)
  u32(end, 0, 0x06054b50); u16(end, 8, 0xffff); u16(end, 10, 0xffff)
  u32(end, 12, 0xffffffff); u32(end, 16, 0xffffffff)
  return new Blob([...parts, ...central, end64.buffer, locator.buffer, end.buffer], { type: 'application/zip' })
}
