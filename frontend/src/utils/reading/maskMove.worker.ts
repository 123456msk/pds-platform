import * as nifti from 'nifti-reader-js'
import type { ReadingSource, VoxelChange } from '../../api/reading'
import type { ExternalGeometry } from './externalMasks'
import type { Vec3 } from './types'
import { prepareNiftiFile, releaseNiftiFile } from './niftiCache'

interface Request { source: ReadingSource; geometry: ExternalGeometry; ids: string[]; delta: Vec3; paths: string[]; stageKeys: string[]; changes: VoxelChange[]; maskChanges: Record<string,VoxelChange[]>; directory: string }
interface Info { file: File; header: nifti.NIFTI1|nifti.NIFTI2; id: string; zone: string; bytes: number }
function headerBytes(g: ExternalGeometry) {
  if (g.dimensions.some(size=>!Number.isInteger(size)||size<1||size>32767)) throw new Error('当前尺寸无法保存为 NIfTI-1 掩膜')
  const bytes=new Uint8Array(352),v=new DataView(bytes.buffer);v.setInt32(0,348,true);v.setInt16(40,3,true)
  for(let a=0;a<3;a++){v.setInt16(42+a*2,g.dimensions[a],true);v.setFloat32(80+a*4,g.spacing[a],true)}
  v.setInt16(48,1,true);v.setInt16(70,2,true);v.setInt16(72,8,true);v.setFloat32(76,1,true);v.setFloat32(108,352,true);v.setFloat32(112,1,true);bytes[123]=2;v.setInt16(254,1,true)
  for(let r=0;r<3;r++){const sign=r<2?-1:1;for(let c=0;c<3;c++)v.setFloat32(280+r*16+c*4,g.direction[c*3+r]*g.spacing[c]*sign,true);v.setFloat32(292+r*16,g.origin[r]*sign,true)}
  bytes.set(new TextEncoder().encode('PDS mask working copy'),148);bytes.set([110,43,49,0],344);return bytes
}
function scalar(view:DataView,offset:number,h:Info['header']){switch(h.datatypeCode){case 2:return view.getUint8(offset);case 4:return view.getInt16(offset,h.littleEndian);case 8:return view.getInt32(offset,h.littleEndian);case 16:return view.getFloat32(offset,h.littleEndian);case 64:return view.getFloat64(offset,h.littleEndian);case 256:return view.getInt8(offset);case 512:return view.getUint16(offset,h.littleEndian);case 768:return view.getUint32(offset,h.littleEndian);default:throw new Error('掩膜像素类型不支持')}}
async function fill(info:Info,z:number,labels:Uint8Array,legacy:boolean){
  const slope=Number.isFinite(info.header.scl_slope)&&info.header.scl_slope!==0?info.header.scl_slope:1,intercept=info.header.scl_slope&&Number.isFinite(info.header.scl_inter)?info.header.scl_inter:0,label=legacy?(info.zone==='wg'?1:info.zone==='pz'?2:3):1
  const block=Math.max(1,Math.floor(4*1024*1024/info.bytes)),start=info.header.vox_offset+z*labels.length*info.bytes
  for(let begin=0;begin<labels.length;begin+=block){const count=Math.min(block,labels.length-begin),v=new DataView(await info.file.slice(start+begin*info.bytes,start+(begin+count)*info.bytes).arrayBuffer());if(v.byteLength!==count*info.bytes)throw new Error('掩膜像素数据不完整');for(let i=0;i<count;i++){const value=scalar(v,i*info.bytes,info.header)*slope+intercept;if(legacy?value>0:value!==0)labels[begin+i]=label}}
}
self.onmessage=async({data}:MessageEvent<Request>)=>{
  const keys:string[]=[],writers:FileSystemWritableFileStream[]=[],opened:string[]=[]
  let root:FileSystemDirectoryHandle|undefined
  try{
    const {source,geometry:g,ids,delta}=data,[nx,ny,nz]=g.dimensions,size=nx*ny,voxelCount=size*nz,legacy=!source.masks.some(mask=>mask.id)
    if(delta.some((value,a)=>!Number.isSafeInteger(value)||Math.abs(value)>g.dimensions[a]))throw new Error('平移量须为图像范围内的整数体素')
    if(size>16*1024*1024)throw new Error('单个掩膜切面过大，无法安全编辑')
    const selected=source.masks.filter(mask=>ids.includes(mask.id||mask.zone)).sort((a,b)=>legacy?['wg','pz','tz'].indexOf(a.zone)-['wg','pz','tz'].indexOf(b.zone):0),infos:Info[]=[]
    if(!selected.length)throw new Error('请选择要平移的掩膜')
    if(legacy&&(selected.length!==3||!['wg','pz','tz'].every(zone=>selected.some(mask=>mask.zone===zone))))throw new Error('前列腺三个分区必须一起平移')
    for(const mask of selected){const key=data.stageKeys[infos.length];keys.push(key);const file=await prepareNiftiFile({file:mask.file,url:mask.url},key),bytes=new Uint8Array(await file.slice(0,544).arrayBuffer()),view=new DataView(bytes.buffer);bytes[view.getInt32(0,true)===348||view.getInt32(0,false)===348?348:540]=0;const header=nifti.readHeader(bytes.buffer),b=header.numBitsPerVoxel/8;if(header.dims.slice(1,4).some((n,a)=>n!==g.dimensions[a])||file.size<header.vox_offset+voxelCount*b)throw new Error('掩膜尺寸或数据无效');infos.push({file,header,bytes:b,id:mask.id||mask.zone,zone:mask.zone})}
    const patches=new Map<string,Map<number,VoxelChange[]>>()
    for(const info of infos){const changes=legacy?data.changes:data.maskChanges[info.id]||[],bySlice=new Map<number,VoxelChange[]>();for(const change of changes){if(!Number.isSafeInteger(change.index)||change.index<0||change.index>=voxelCount||!Number.isInteger(change.label)||change.label<0||change.label>(legacy?3:1))throw new Error('掩膜修改坐标或标签无效');const z=Math.floor(change.index/size),list=bySlice.get(z)||[];list.push(change);bySlice.set(z,list)}patches.set(info.id,bySlice)}
    root=await(await navigator.storage.getDirectory()).getDirectoryHandle(data.directory,{create:true})
    for(const path of data.paths){const writer=await(await root.getFileHandle(path,{create:true})).createWritable();writers.push(writer);opened.push(path);await writer.write(headerBytes(g))}
    let movedVoxels=0,clippedVoxels=0
    // Read and write only one native mask slice at a time. Whole-volume work stays off the UI thread.
    for(let sourceZ=0;sourceZ<nz;sourceZ++){
      const targetZ=sourceZ+delta[2],layers=legacy?[new Uint8Array(size)]:infos.map(()=>new Uint8Array(size))
      for(let m=0;m<infos.length;m++)await fill(infos[m],sourceZ,layers[legacy?0:m],legacy)
      for(let m=0;m<layers.length;m++)for(const change of patches.get(infos[legacy?0:m].id)?.get(sourceZ)||[])layers[m][change.index%size]=change.label
      const output=infos.map(()=>new Uint8Array(size))
      for(let y=0;y<ny;y++)for(let x=0;x<nx;x++){
        const from=x+nx*y,tx=x+delta[0],ty=y+delta[1],inside=targetZ>=0&&targetZ<nz&&tx>=0&&tx<nx&&ty>=0&&ty<ny
        if(legacy){const label=layers[0][from];if(!label)continue;if(!inside){clippedVoxels++;continue}const to=tx+nx*ty;for(let m=0;m<infos.length;m++)output[m][to]=infos[m].zone==='wg'?1:Number(label===(infos[m].zone==='pz'?2:3));movedVoxels++}
        else for(let m=0;m<layers.length;m++)if(layers[m][from]){if(inside){output[m][tx+nx*ty]=1;movedVoxels++}else clippedVoxels++}
      }
      if(targetZ>=0&&targetZ<nz)for(let m=0;m<writers.length;m++){await writers[m].seek(352+targetZ*size);await writers[m].write(output[m])}
      if(sourceZ%8===0)self.postMessage({progress:(sourceZ+1)/nz})
    }
    for(const writer of writers){await writer.truncate(352+voxelCount);await writer.close()}
    writers.length=0
    const files=await Promise.all(data.paths.map(async(path,index)=>({id:infos[index].id,path,file:await(await root!.getFileHandle(path)).getFile()})))
    await Promise.all(keys.splice(0).map(key=>releaseNiftiFile(key).catch(()=>{})))
    self.postMessage({files,movedVoxels,clippedVoxels})
  }catch(error){for(const writer of writers)await writer.abort().catch(()=>{});if(root)for(const path of opened)await root.removeEntry(path).catch(()=>{});await Promise.all(keys.splice(0).map(key=>releaseNiftiFile(key).catch(()=>{})));self.postMessage({error:error instanceof Error?error.message:'掩膜平移失败'})}
  finally{await Promise.all(keys.map(key=>releaseNiftiFile(key).catch(()=>{})))}
}
