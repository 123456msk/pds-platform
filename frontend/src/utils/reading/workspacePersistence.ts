import type { ReadingSource } from '../../api/reading'
import { randomId } from '../randomId'
import { bakeEditedMaskFiles } from './maskTranslation'
import { releaseMaskWorkFiles } from './maskFiles'
import { WORKSPACE_MANIFEST, workspaceName, workspacePath, type WorkspaceEntry, type WorkspaceManifest } from './workspaceFormat'

interface WorkspaceOptions { signal?: AbortSignal; onProgress?: (value: { completed: number; total: number; message: string }) => void }
type WritableDirectory = FileSystemDirectoryHandle & { queryPermission(options:{mode:'readwrite'}):Promise<PermissionState>; requestPermission(options:{mode:'readwrite'}):Promise<PermissionState> }
type Pickers = Window & {
  showDirectoryPicker?: (options:{id:string;mode:'readwrite'})=>Promise<WritableDirectory>
  showSaveFilePicker?: (options:{suggestedName:string;types:{description:string;accept:Record<string,string[]>}[]})=>Promise<FileSystemFileHandle>
}
let directory: WritableDirectory | undefined
let saving = false
const copiedOriginals = new Map<File, string>()
const exportDirectory = `pds-workspace-exports-${Date.now()}-${randomId()}`
const check = (signal?:AbortSignal) => { if(signal?.aborted)throw new DOMException('保存已取消','AbortError') }
export function resetLocalWorkspaceDestination(){directory=undefined;copiedOriginals.clear()}
export function localWorkspaceDestination(){return directory?.name}
async function cleanupStaleExports(){
  if(!navigator.storage?.getDirectory)return
  const root=await navigator.storage.getDirectory()
  for await(const[name,handle]of(root as FileSystemDirectoryHandle&{entries():AsyncIterableIterator<[string,FileSystemHandle]>}).entries()){
    const match=/^pds-workspace-exports-(\d+)-[a-f0-9-]+$/.exec(name)
    if(match&&handle.kind==='directory'&&Number(match[1])<Date.now()-86400000)await root.removeEntry(name,{recursive:true}).catch(()=>{})
  }
}

async function snapshot(sources:ReadingSource[], displayStates:Record<string,unknown>, options:WorkspaceOptions) {
  if(!sources.length)throw new Error('请先打开影像')
  if(sources.some(source=>!source.image.file&&!source.image.dicomFiles?.length))throw new Error('本地工作区只能保存本地导入的影像')
  const version=randomId(), entries:WorkspaceEntry[]=[], leases:File[]=[]
  const manifest:WorkspaceManifest={format:'pds-reading-workspace',version:1,createdAt:new Date().toISOString(),sources:[],displayStates:JSON.parse(JSON.stringify(displayStates))}
  try{
    for(let i=0;i<sources.length;i++){
      check(options.signal)
      const source=sources[i],id=String(i+1).padStart(4,'0')+'-'+source.id.replace(/[^a-zA-Z0-9_-]/g,'_'), originals=source.image.dicomFiles||[source.image.file!]
      const imagePaths=originals.map((file,index)=>`images/${id}/${String(index+1).padStart(6,'0')}_${workspaceName(file.name)}`)
      originals.forEach((file,index)=>entries.push({path:imagePaths[index],file}))
      const record:WorkspaceManifest['sources'][number]={id:source.id,label:source.label,kind:source.kind,image:{paths:imagePaths,name:source.image.name,dicom:!!source.image.dicomFiles,sizes:originals.map(file=>file.size)},masks:[]}
      options.onProgress?.({completed:i,total:sources.length,message:`正在保存 ${source.label}`})
      const masks=await bakeEditedMaskFiles(source);leases.push(...masks.map(mask=>mask.file));check(options.signal)
      for(let m=0;m<masks.length;m++){
        const value=masks[m],metadata=source.masks.find(mask=>(mask.id||mask.zone)===value.id)!
        const extension=value.file.name.endsWith('.nii.gz')?'.nii.gz':'.nii'
        const path=`masks/${version}/${id}/${String(m+1).padStart(3,'0')}_${workspaceName(metadata.name).replace(/\.nii(?:\.gz)?$/i,'')}${extension}`
        entries.push({path,file:value.file});record.masks.push({path,size:value.file.size,id:value.id,zone:metadata.zone,label:metadata.label,color:metadata.color})
      }
      manifest.sources.push(record)
    }
    const json=JSON.stringify(manifest,null,2)
    if(json.length>4*1024*1024)throw new Error('工作区目录信息过大，请减少本次影像数量')
    const manifestFile=new File([json],WORKSPACE_MANIFEST,{type:'application/json'})
    return{entries,manifest:manifestFile,release:()=>releaseMaskWorkFiles(leases)}
  }catch(error){releaseMaskWorkFiles(leases);throw error}
}
async function targetFile(root:FileSystemDirectoryHandle,path:string){
  const parts=workspacePath(path).split('/');let parent=root
  for(const part of parts.slice(0,-1))parent=await parent.getDirectoryHandle(part,{create:true})
  return parent.getFileHandle(parts[parts.length-1],{create:true})
}
async function writeFile(handle:FileSystemFileHandle,file:File,signal?:AbortSignal){
  check(signal);const writable=await handle.createWritable()
  try{await file.stream().pipeTo(writable,{signal});check(signal)}catch(error){await writable.abort().catch(()=>{});throw error}
}
/** First call must originate in a click/key event. The manifest is atomically committed last. */
export async function saveLocalWorkspace(sources:ReadingSource[],displayStates:Record<string,unknown>={},options:WorkspaceOptions={}):Promise<{saved:boolean;directoryName?:string}>{
  if(saving)throw new Error('工作区正在保存，请稍候')
  const pickers=window as Pickers
  if(!pickers.showDirectoryPicker){const result=await exportLocalWorkspace(sources,displayStates,options);return{saved:result.saved}}
  // Call the picker before any preparation awaits, preserving browser user activation.
  const chosen=directory?Promise.resolve(directory):pickers.showDirectoryPicker({id:'pds-reading-workspace',mode:'readwrite'})
  saving=true
  let current:Awaited<ReturnType<typeof snapshot>>|undefined
  try{
    const root=await chosen
    if(await root.queryPermission({mode:'readwrite'})!=='granted'&&await root.requestPermission({mode:'readwrite'})!=='granted')throw new Error('未获得文件夹写入权限，修改仍保留在工作区')
    if(directory!==root){copiedOriginals.clear();directory=root}
    current=await snapshot(sources,displayStates,options)
    let completed=0
    for(const entry of current.entries){
      check(options.signal)
      const handle=await targetFile(root,entry.path)
      const reused=entry.path.startsWith('images/')&&copiedOriginals.get(entry.file)===entry.path&&(await handle.getFile()).size===entry.file.size
      if(!reused)await writeFile(handle,entry.file,options.signal)
      if(entry.path.startsWith('images/'))copiedOriginals.set(entry.file,entry.path)
      options.onProgress?.({completed:++completed,total:current.entries.length,message:`正在写入 ${workspaceName(entry.path)}`})
    }
    // Previous manifest and every file it references remain usable if any earlier write fails.
    await writeFile(await targetFile(root,WORKSPACE_MANIFEST),current.manifest,options.signal)
    return{saved:true,directoryName:root.name}
  }finally{current?.release();saving=false}
}
export async function exportLocalWorkspace(sources:ReadingSource[],displayStates:Record<string,unknown>={},options:WorkspaceOptions={}):Promise<{saved:boolean;name:string}>{
  if(saving)throw new Error('工作区正在保存，请稍候')
  const name=`PDS-workspace-${new Date().toISOString().slice(0,10)}.zip`,picker=(window as Pickers).showSaveFilePicker
  const target=picker?picker({suggestedName:name,types:[{description:'PDS 阅片工作区',accept:{'application/zip':['.zip']}}]}):Promise.resolve(undefined)
  saving=true
  let current:Awaited<ReturnType<typeof snapshot>>|undefined
  try{
    const handle=await target;void cleanupStaleExports().catch(()=>{});current=await snapshot(sources,displayStates,options);check(options.signal)
    const entries=[{path:WORKSPACE_MANIFEST,file:current.manifest},...current.entries]
    const output=await new Promise<File|undefined>((resolve,reject)=>{
      const worker=new Worker(new URL('./workspaceZip.worker.ts',import.meta.url),{type:'module'})
      let cancelled=false,abortTimer:ReturnType<typeof setTimeout>|undefined
      const stop=()=>{clearTimeout(abortTimer);worker.terminate();options.signal?.removeEventListener('abort',abort)}
      const abort=()=>{cancelled=true;worker.postMessage({cancel:true});abortTimer=setTimeout(()=>{stop();reject(new DOMException('导出已取消','AbortError'))},10000)}
      options.signal?.addEventListener('abort',abort,{once:true})
      worker.onmessage=({data})=>{if(data.progress){options.onProgress?.({completed:data.progress.bytes,total:data.progress.totalBytes,message:'正在导出完整工作区'});return}stop();if(cancelled)reject(new DOMException('导出已取消','AbortError'));else if(data.error)reject(new Error(data.error));else resolve(data.file)}
      worker.onerror=event=>{stop();reject(new Error(event.message||'工作区导出失败'))}
      worker.postMessage({entries,target:handle,directory:exportDirectory,name:randomId()+'.zip'})
    })
    if(output){
      const url=URL.createObjectURL(output),link=document.createElement('a');link.href=url;link.download=name;link.click()
      window.setTimeout(()=>URL.revokeObjectURL(url),120000)
      // A download prompt is not proof of a successful disk commit. Keep unsaved indicators.
      return{saved:false,name}
    }
    return{saved:true,name}
  }finally{current?.release();saving=false}
}
