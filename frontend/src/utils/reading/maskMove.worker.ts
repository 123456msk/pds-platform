import * as nifti from 'nifti-reader-js'
import type { ReadingSource, VoxelChange } from '../../api/reading'
import type { ExternalGeometry } from './externalMasks'
import type { Vec3 } from './types'
import { prepareIndexedReadingFile, prepareNiftiFile, releaseNiftiFile } from './niftiCache'
import { openRemoteNifti, type NiftiReader } from './remoteNifti'
import { MovedGlandExtent } from './movedGlandExtent'

interface Request { source: ReadingSource; geometry: ExternalGeometry; axialAxis?: 0 | 1 | 2; displayCounts?: number[]; ids: string[]; delta: Vec3; paths: string[]; stageKeys: string[]; sharedStages?: Record<string, string | undefined>; changes: VoxelChange[]; maskChanges: Record<string,VoxelChange[]>; directory: string; buffered?: boolean; cacheScope?: string }
interface Info {
  file: NiftiReader
  header: nifti.NIFTI1 | nifti.NIFTI2
  id: string
  zone: string
  bytes: number
  readAhead?: { start: number; bytes: ArrayBuffer }
}
const READ_AHEAD_BYTES = 4 * 1024 * 1024
const MAX_BUFFERED_MASK_BYTES = 160 * 1024 * 1024
const MAX_COMPRESSED_MASK_BYTES = 128 * 1024 * 1024

async function bufferedMaskInput(mask: ReadingSource['masks'][number], key: string, cacheScope?: string): Promise<NiftiReader> {
  if (mask.file) return prepareIndexedReadingFile({ file: mask.file, cacheScope }, key)
  return openRemoteNifti(mask.url, () => undefined)
}

function compressedMaskOutput(path: string, account: (size: number) => void) {
  const stream = new CompressionStream('gzip'), writer = stream.writable.getWriter()
  const reader = stream.readable.getReader()
  const file = (async () => {
    const parts: Uint8Array<ArrayBuffer>[] = []
    try {
      for (;;) {
        const value = await reader.read()
        if (value.done) return new File(parts, `${path}.gz`, { type: 'application/gzip' })
        account(value.value.byteLength)
        parts.push(new Uint8Array(value.value))
      }
    } catch (error) {
      await reader.cancel(error).catch(() => {})
      throw error
    }
  })()
  void file.catch(() => undefined)
  return { writer, file }
}
function headerBytes(g: ExternalGeometry) {
  if (g.dimensions.some(size=>!Number.isInteger(size)||size<1||size>32767)) throw new Error('当前尺寸无法保存为 NIfTI-1 掩膜')
  const bytes=new Uint8Array(352),v=new DataView(bytes.buffer);v.setInt32(0,348,true);v.setInt16(40,3,true)
  for(let a=0;a<3;a++){v.setInt16(42+a*2,g.dimensions[a],true);v.setFloat32(80+a*4,g.spacing[a],true)}
  v.setInt16(48,1,true);v.setInt16(70,2,true);v.setInt16(72,8,true);v.setFloat32(76,1,true);v.setFloat32(108,352,true);v.setFloat32(112,1,true);bytes[123]=2;v.setInt16(254,1,true)
  for(let r=0;r<3;r++){const sign=r<2?-1:1;for(let c=0;c<3;c++)v.setFloat32(280+r*16+c*4,g.direction[c*3+r]*g.spacing[c]*sign,true);v.setFloat32(292+r*16,g.origin[r]*sign,true)}
  bytes.set(new TextEncoder().encode('PDS mask working copy'),148);bytes.set([110,43,49,0],344);return bytes
}
function scalar(view:DataView,offset:number,h:Info['header']){switch(h.datatypeCode){case 2:return view.getUint8(offset);case 4:return view.getInt16(offset,h.littleEndian);case 8:return view.getInt32(offset,h.littleEndian);case 16:return view.getFloat32(offset,h.littleEndian);case 64:return view.getFloat64(offset,h.littleEndian);case 256:return view.getInt8(offset);case 512:return view.getUint16(offset,h.littleEndian);case 768:return view.getUint32(offset,h.littleEndian);default:throw new Error('掩膜像素类型不支持')}}
async function maskBytes(info: Info, from: number, size: number) {
  const to = from + size
  let block = info.readAhead
  if (!block || from < block.start || to > block.start + block.bytes.byteLength) {
    block = { start: from, bytes: await info.file.slice(from, Math.min(info.file.size, Math.max(to, from + READ_AHEAD_BYTES))).arrayBuffer() }
    info.readAhead = block
  }
  if (to > block.start + block.bytes.byteLength) throw new Error('掩膜像素数据不完整')
  return { bytes: block.bytes, offset: from - block.start }
}
async function fill(info:Info,z:number,labels:Uint8Array,legacy:boolean){
  const slope=Number.isFinite(info.header.scl_slope)&&info.header.scl_slope!==0?info.header.scl_slope:1,intercept=info.header.scl_slope&&Number.isFinite(info.header.scl_inter)?info.header.scl_inter:0,label=legacy?(info.zone==='wg'?1:info.zone==='pz'?2:3):1
  const block=Math.max(1,Math.floor(READ_AHEAD_BYTES/info.bytes)),start=info.header.vox_offset+z*labels.length*info.bytes
  for (let begin = 0; begin < labels.length; begin += block) {
    const count = Math.min(block, labels.length - begin)
    const { bytes, offset } = await maskBytes(info, start + begin * info.bytes, count * info.bytes)
    if (!legacy && info.header.datatypeCode === 2 && slope === 1 && !intercept) {
      labels.set(new Uint8Array(bytes, offset, count), begin)
      continue
    }
    const view = new DataView(bytes, offset, count * info.bytes)
    for (let i = 0; i < count; i++) {
      const value = scalar(view, i * info.bytes, info.header) * slope + intercept
      if (legacy ? value > 0 : value !== 0) labels[begin + i] = label
    }
  }
}
self.onmessage=async({data}:MessageEvent<Request>)=>{
  const keys:string[]=[],writers:FileSystemWritableFileStream[]=[],opened:string[]=[]
  const compressed:ReturnType<typeof compressedMaskOutput>[]=[]
  const releaseInputs = () => Promise.all(keys.splice(0).map(key => releaseNiftiFile(key, data.buffered).catch(() => {})))
  let root:FileSystemDirectoryHandle|undefined
  try{
    const {source,geometry:g,ids,delta,buffered}=data,[nx,ny,nz]=g.dimensions,size=nx*ny,voxelCount=size*nz,legacy=!source.masks.some(mask=>mask.id)
    if(delta.some((value,a)=>!Number.isSafeInteger(value)||Math.abs(value)>g.dimensions[a]))throw new Error('平移量须为图像范围内的整数体素')
    if(size>16*1024*1024)throw new Error('单个掩膜切面过大，无法安全编辑')
    const selected=source.masks.filter(mask=>ids.includes(mask.id||mask.zone)).sort((a,b)=>legacy?['wg','pz','tz'].indexOf(a.zone)-['wg','pz','tz'].indexOf(b.zone):0),infos:Info[]=[]
    if(!selected.length)throw new Error('请选择要平移的掩膜')
    if(legacy&&(selected.length!==3||!['wg','pz','tz'].every(zone=>selected.some(mask=>mask.zone===zone))))throw new Error('前列腺三个分区必须一起平移')
    const header=headerBytes(g)
    const compress = buffered && (selected.length > 1 || !delta.some(Boolean)) && typeof CompressionStream === 'function'
    if(buffered&&!compress&&(header.byteLength+voxelCount)*selected.length>MAX_BUFFERED_MASK_BYTES)throw new Error('本次完整掩膜超过 HTTP 阅片的内存上限，请用本机地址或 HTTPS 执行整幅掩膜操作')
    for(const mask of selected){
      const sharedKey = data.sharedStages?.[mask.id || mask.zone]
      const key = sharedKey ?? data.stageKeys[infos.length]
      if (!sharedKey && (!buffered || mask.file)) keys.push(key)
      const file=buffered?await bufferedMaskInput(mask,key,data.cacheScope):await prepareNiftiFile({file:mask.file,url:mask.url,cacheScope:sharedKey ? data.cacheScope : undefined},key)
      const bytes=new Uint8Array(await file.slice(0,544).arrayBuffer()),view=new DataView(bytes.buffer)
      bytes[view.getInt32(0,true)===348||view.getInt32(0,false)===348?348:540]=0
      const inputHeader=nifti.readHeader(bytes.buffer),b=inputHeader.numBitsPerVoxel/8
      if(inputHeader.dims.slice(1,4).some((n,a)=>n!==g.dimensions[a])||file.size<inputHeader.vox_offset+voxelCount*b)throw new Error('掩膜尺寸或数据无效')
      infos.push({file,header:inputHeader,bytes:b,id:mask.id||mask.zone,zone:mask.zone})
    }
    const patches=new Map<string,Map<number,VoxelChange[]>>()
    for(const info of infos){const changes=legacy?data.changes:data.maskChanges[info.id]||[],bySlice=new Map<number,VoxelChange[]>();for(const change of changes){if(!Number.isSafeInteger(change.index)||change.index<0||change.index>=voxelCount||!Number.isInteger(change.label)||change.label<0||change.label>(legacy?3:1))throw new Error('掩膜修改坐标或标签无效');const z=Math.floor(change.index/size),list=bySlice.get(z)||[];list.push(change);bySlice.set(z,list)}patches.set(info.id,bySlice)}
    const parts:Blob[][]=[]
    if(compress){
      let compressedBytes=0
      for(const path of data.paths){
        const output=compressedMaskOutput(path,size=>{
          compressedBytes+=size
          if(compressedBytes>MAX_COMPRESSED_MASK_BYTES)throw new Error('压缩后的掩膜超出 HTTP 阅片内存上限，请通过本机地址或 HTTPS 保存')
        })
        compressed.push(output);await output.writer.write(header)
      }
    }else if(buffered){
      const emptySlice=new Blob([new Uint8Array(size)])
      for(const _ of infos)parts.push(Array<Blob>(nz).fill(emptySlice))
    }else{
      root=await(await navigator.storage.getDirectory()).getDirectoryHandle(data.directory,{create:true})
      for(const path of data.paths){const writer=await(await root.getFileHandle(path,{create:true})).createWritable();writers.push(writer);opened.push(path);await writer.write(header)}
    }
    // Shifted Z indices are still written in increasing order. Pad the leading
    // or trailing slices so multiple large masks can be streamed over LAN HTTP.
    const blank = compressed.length && delta[2] ? new Uint8Array(size) : null
    if (blank && delta[2] > 0) {
      for (const output of compressed) for (let z = 0; z < delta[2]; z++) await output.writer.write(blank)
    }
    let movedVoxels=0,clippedVoxels=0
    const axis = data.axialAxis
    const inputCounts = axis !== undefined && data.displayCounts?.length === g.dimensions[axis] ? data.displayCounts : undefined
    const before = inputCounts && new Float64Array(inputCounts.length)
    const surviving = inputCounts && new Float64Array(inputCounts.length)
    const gland = infos.findIndex(info => info.zone === 'wg')
    const extent = !inputCounts && gland >= 0 && axis !== undefined && delta.some(Boolean)
      ? new MovedGlandExtent(axis, g.dimensions[axis], source.stage === 'segmentation') : undefined
    // Read and write only one native mask slice at a time. Whole-volume work stays off the UI thread.
    for(let sourceZ=0;sourceZ<nz;sourceZ++){
      const targetZ=sourceZ+delta[2],layers=legacy?[new Uint8Array(size)]:infos.map(()=>new Uint8Array(size))
      const zInside = targetZ >= 0 && targetZ < nz
      for(let m=0;m<infos.length;m++)await fill(infos[m],sourceZ,layers[legacy?0:m],legacy)
      for(let m=0;m<layers.length;m++)for(const change of patches.get(infos[legacy?0:m].id)?.get(sourceZ)||[])layers[m][change.index%size]=change.label
      const output=infos.map(()=>new Uint8Array(size))
      const nonempty = new Set<number>()
      for (let m = 0; m < layers.length; m++) {
        const pixels = layers[m]
        const words = new Uint32Array(pixels.buffer, pixels.byteOffset, Math.floor(pixels.length / 4))
        for (let from = 0; from < pixels.length; from++) {
          if (from % 4 === 0 && from / 4 < words.length && !words[from / 4]) { from += 3; continue }
          const label = pixels[from]
          if (!label) continue
          const x = from % nx, y = Math.floor(from / nx), tx = x + delta[0], ty = y + delta[1]
          const inside = zInside && tx >= 0 && tx < nx && ty >= 0 && ty < ny
          if (!legacy && before && surviving) {
            const slice = axis === 2 ? sourceZ : axis === 1 ? y : x
            before[slice]++
            if (inside) surviving[slice]++
          }
          if (!inside) { clippedVoxels++; continue }
          const to = tx + nx * ty
          if (legacy) {
            for (let i = 0; i < infos.length; i++) {
              const zone = infos[i].zone, value = zone === 'wg' || label === (zone === 'pz' ? 2 : 3)
              if (value) { output[i][to] = 1; nonempty.add(i) }
            }
          } else { output[m][to] = 1; nonempty.add(m) }
          movedVoxels++
        }
      }
      if (extent && zInside) extent.add(output[gland], nx, targetZ)
      if(zInside)for(let m=0;m<infos.length;m++){
        if(compress)await compressed[m].writer.write(output[m])
        else if (nonempty.has(m)) {
          // Untouched ranges of the newly created file read as zeros after truncation to its full size.
          if(buffered)parts[m][targetZ]=new Blob([output[m]])
          else{await writers[m].seek(352+targetZ*size);await writers[m].write(output[m])}
        }
      }
      if(sourceZ%8===0)self.postMessage({progress:(sourceZ+1)/nz})
    }
    if (blank && delta[2] < 0) {
      for (const output of compressed) for (let z = 0; z < -delta[2]; z++) await output.writer.write(blank)
    }
    await Promise.all(compressed.map(output=>output.writer.close()))
    for(const writer of writers){await writer.truncate(352+voxelCount);await writer.close()}
    writers.length=0
    const files=await Promise.all(data.paths.map(async(path,index)=>({id:infos[index].id,path,file:compress
      ?await compressed[index].file:buffered
      ?new File([header,...parts[index]],path,{type:'application/octet-stream'})
      :await(await root!.getFileHandle(path)).getFile()})))
    await releaseInputs()
    let glandExtent = extent?.result()
    if (inputCounts && before && surviving && axis !== undefined) {
      // Keep old localization outliers outside the display range, including when
      // an individual layer moves and the other prostate layers stay in place.
      const occupied = inputCounts.map((count, i) => Math.max(0, count - before[i]))
      for (let i = 0; i < occupied.length; i++) {
        const target = i + delta[axis]
        if (target >= 0 && target < occupied.length) occupied[target] += Math.min(inputCounts[i], surviving[i])
      }
      const start = occupied.findIndex(count => count > 0)
      let end = occupied.length - 1
      while (end >= 0 && !occupied[end]) end--
      glandExtent = { axis, count: occupied.length, occupied_counts: occupied, range: start < 0 ? null : { start, end } }
    }
    self.postMessage({files,movedVoxels,clippedVoxels,glandExtent})
  } catch (error) {
    await Promise.all(compressed.map(output => output.writer.abort(error).catch(() => {})))
    for (const writer of writers) await writer.abort().catch(() => {})
    if (root) for (const path of opened) await root.removeEntry(path).catch(() => {})
    await releaseInputs()
    const message = error instanceof DOMException && error.name === 'QuotaExceededError'
      ? '浏览器本地缓存空间不足，请关闭不再使用的影像或释放磁盘空间后重试'
      : error instanceof Error ? error.message : '掩膜平移失败'
    self.postMessage({ error: message })
  }
}
