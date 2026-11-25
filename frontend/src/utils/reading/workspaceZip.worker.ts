import type { WorkspaceEntry } from './workspaceFormat'
import { workspacePath } from './workspaceFormat'

const crcTable = new Uint32Array(256)
for (let n = 0; n < 256; n++) { let c = n; for (let bit = 0; bit < 8; bit++) c = c & 1 ? 0xedb88320 ^ c >>> 1 : c >>> 1; crcTable[n] = c >>> 0 }
const block = (length: number) => { const bytes = new Uint8Array(length); return { bytes, view: new DataView(bytes.buffer) } }
const u64 = (view: DataView, offset: number, value: number) => { if (!Number.isSafeInteger(value) || value < 0) throw new Error('工作区过大'); view.setBigUint64(offset, BigInt(value), true) }

/** ZIP64 STORE. The download fallback joins original File references after a bounded CRC scan. */
let cancelled = false
self.onmessage = async ({ data }: MessageEvent<{ entries: WorkspaceEntry[]; target?: FileSystemFileHandle; directory: string; name: string; cancel?: boolean }>) => {
  if(data.cancel){cancelled=true;return}
  let writer: FileSystemWritableFileStream | undefined, temporary: FileSystemDirectoryHandle | undefined
  try {
    if (!data.entries.length || data.entries.length > 100000) throw new Error('工作区文件数量超出范围')
    let handle = data.target
    if (!handle && typeof navigator.storage?.getDirectory === 'function') {
      temporary = await (await navigator.storage.getDirectory()).getDirectoryHandle(data.directory, {create:true})
      handle = await temporary.getFileHandle(data.name, {create:true})
    }
    writer = await handle?.createWritable()
    const parts: BlobPart[] = []
    let offset = 0, completed = 0, doneBytes = 0
    const totalBytes = data.entries.reduce((sum, entry) => sum + entry.file.size, 0)
    const central: { name: Uint8Array; offset: number; size: number; crc: number }[] = [], names = new Set<string>()
    const check = () => { if (cancelled) throw new DOMException('导出已取消', 'AbortError') }
    const write = async (bytes: Uint8Array<ArrayBuffer>) => {
      check()
      if (writer) await writer.write(bytes)
      else parts.push(bytes)
      offset += bytes.length
    }
    for (const entry of data.entries) {
      workspacePath(entry.path)
      if (names.has(entry.path)) throw new Error('工作区文件路径重复')
      names.add(entry.path)
      const name = new TextEncoder().encode(entry.path)
      if (name.length > 65535) throw new Error('工作区文件路径过长')
      const start = offset, header = block(30 + name.length + 20), v = header.view
      v.setUint32(0, 0x04034b50, true); v.setUint16(4, 45, true); v.setUint16(6, 0x0808, true)
      v.setUint32(18, 0xffffffff, true); v.setUint32(22, 0xffffffff, true); v.setUint16(26, name.length, true); v.setUint16(28, 20, true)
      header.bytes.set(name,30); v.setUint16(30+name.length,1,true); v.setUint16(32+name.length,16,true); u64(v,34+name.length,entry.file.size); u64(v,42+name.length,entry.file.size)
      await write(header.bytes)
      let crc = 0xffffffff
      for (let position = 0; position < entry.file.size; position += 2 * 1024 * 1024) {
        check()
        const bytes = new Uint8Array(await entry.file.slice(position, Math.min(entry.file.size,position+2*1024*1024)).arrayBuffer())
        for (let i=0;i<bytes.length;i++) crc = crcTable[(crc ^ bytes[i]) & 255] ^ crc >>> 8
        if (writer) await write(bytes)
        doneBytes += bytes.length
        self.postMessage({progress:{completed,total:data.entries.length,bytes:doneBytes,totalBytes}})
      }
      if (!writer) { parts.push(entry.file); offset += entry.file.size }
      crc = (crc ^ 0xffffffff) >>> 0
      const descriptor = block(24); descriptor.view.setUint32(0,0x08074b50,true); descriptor.view.setUint32(4,crc,true); u64(descriptor.view,8,entry.file.size);u64(descriptor.view,16,entry.file.size); await write(descriptor.bytes)
      central.push({name,offset:start,size:entry.file.size,crc});completed++
    }
    const directoryOffset = offset
    for (const item of central) {
      const header = block(46+item.name.length+28),v=header.view
      v.setUint32(0,0x02014b50,true);v.setUint16(4,45,true);v.setUint16(6,45,true);v.setUint16(8,0x0808,true);v.setUint32(16,item.crc,true);v.setUint32(20,0xffffffff,true);v.setUint32(24,0xffffffff,true);v.setUint16(28,item.name.length,true);v.setUint16(30,28,true);v.setUint32(42,0xffffffff,true);header.bytes.set(item.name,46)
      const p=46+item.name.length;v.setUint16(p,1,true);v.setUint16(p+2,24,true);u64(v,p+4,item.size);u64(v,p+12,item.size);u64(v,p+20,item.offset);await write(header.bytes)
    }
    const directorySize=offset-directoryOffset,largeOffset=offset,large=block(56),lv=large.view
    lv.setUint32(0,0x06064b50,true);u64(lv,4,44);lv.setUint16(12,45,true);lv.setUint16(14,45,true);u64(lv,24,central.length);u64(lv,32,central.length);u64(lv,40,directorySize);u64(lv,48,directoryOffset);await write(large.bytes)
    const locator=block(20);locator.view.setUint32(0,0x07064b50,true);u64(locator.view,8,largeOffset);locator.view.setUint32(16,1,true);await write(locator.bytes)
    const end=block(22);end.view.setUint32(0,0x06054b50,true);end.view.setUint16(8,65535,true);end.view.setUint16(10,65535,true);end.view.setUint32(12,0xffffffff,true);end.view.setUint32(16,0xffffffff,true);await write(end.bytes)
    check()
    await writer?.close();writer=undefined
    const file = data.target ? undefined : handle ? await handle.getFile() : new File(parts, data.name, { type: 'application/zip' })
    self.postMessage({done:true,file,size:offset})
  } catch(error) { await writer?.abort().catch(()=>{});if(temporary)await temporary.removeEntry(data.name).catch(()=>{});self.postMessage({error:error instanceof Error?error.message:'工作区导出失败'}) }
}
