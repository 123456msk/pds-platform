import type { DicomHeader, dicomGeometry } from './externalHeaders'
import type { ReadingLoadOptions, ReadingVolume } from './types'
import type { ReadingSession } from './loadVolume'
import { randomId } from '../randomId'
const directory=`pds-dicom-stage-${Date.now()}-${randomId()}`,budget=2*1024*1024*1024
const workspaceReady=new Promise<void>(resolve=>{
  if(!navigator.locks){resolve();return}
  void navigator.locks.request(directory,async()=>{
    resolve()
    await new Promise<void>(release=>window.addEventListener('pagehide',event=>{if(!event.persisted)release()}))
  }).catch(()=>resolve())
})
export function supportsDicomStaging() { return typeof navigator.storage?.getDirectory === 'function' }
async function cleanupAbandonedStages(){
  if(!navigator.storage?.getDirectory||!navigator.locks)return
  await workspaceReady
  const root=await navigator.storage.getDirectory()
  for await(const[name,handle]of(root as FileSystemDirectoryHandle&{entries():AsyncIterableIterator<[string,FileSystemHandle]>}).entries()){
    const match=/^pds-dicom-stage-(\d+)-[a-f0-9-]+$/.exec(name)
    if(!match||handle.kind!=='directory'||Number(match[1])>=Date.now()-86400000)continue
    await navigator.locks.request(name,{ifAvailable:true},async lock=>{if(lock)await root.removeEntry(name,{recursive:true}).catch(()=>{})})
  }
}
void cleanupAbandonedStages().catch(()=>{})
type Stage={name:string;bytes:number;active:number;session?:ReadingSession;sessionReady?:Promise<ReadingSession>;file?:File;cancel():void;ready:Promise<{file:File;windowLow?:number;windowHigh?:number}>}
const stages=new Map<string,Stage>()
async function removeStage(key:string,entry:Stage){
  if(stages.get(key)===entry)stages.delete(key)
  entry.cancel()
  // Let the writer abort before removing its directory; an abandoned awaiting view
  // may never have assigned entry.file, but the staged File still needs releasing.
  const output=await entry.ready.catch(()=>undefined)
  entry.session?.dispose()
  const file=entry.file||output?.file
  if(file){const{releaseReadingSources}=await import('./loadVolume');await releaseReadingSources([{image:{file},masks:[]}])}
  try{const root=await(await navigator.storage.getDirectory()).getDirectoryHandle(directory);await root.removeEntry(entry.name)}catch{/* Cancellation owns incomplete output cleanup. */}
}
export function clearDicomStages(){
  const removals=[...stages].map(([key,entry])=>removeStage(key,entry))
  void Promise.all(removals).then(async()=>{
    if(!stages.size&&supportsDicomStaging())await(await navigator.storage.getDirectory()).removeEntry(directory,{recursive:true})
  }).catch(()=>{})
}
function trim(){let bytes=[...stages.values()].reduce((n,entry)=>n+entry.bytes,0);for(const[key,entry]of stages){if(bytes<=budget&&stages.size<=8)break;if(!entry.active){bytes-=entry.bytes;void removeStage(key,entry)}}}
/** One native Float32 file per selected temporal/b-value frame, shared by all three planes. */
export async function loadStagedDicom(key:string,files:File[],metadata:DicomHeader[],geometry:ReturnType<typeof dicomGeometry>,frameIndex:number,options:ReadingLoadOptions,signal:AbortSignal):Promise<ReadingVolume>{
  await workspaceReady
  if(signal.aborted)throw new DOMException('Cancelled','AbortError')
  let entry=stages.get(key)
  if(!entry){
    const name=randomId()+'.nii',worker=new Worker(new URL('./dicomStage.worker.ts',import.meta.url),{type:'module'})
    let cancel=()=>{},cancelled=false,finished=false,kill:ReturnType<typeof setTimeout>|undefined
    const ready=new Promise<{file:File;windowLow?:number;windowHigh?:number}>((resolve,reject)=>{
      const stop=()=>{finished=true;clearTimeout(kill);worker.terminate()}
      cancel=()=>{if(finished||cancelled)return;cancelled=true;worker.postMessage({cancel:true});kill=setTimeout(()=>{stop();reject(new DOMException('Cancelled','AbortError'))},10000)}
      worker.onmessage=({data})=>{stop();if(cancelled)reject(new DOMException('Cancelled','AbortError'));else if(data.error)reject(new Error(data.error));else resolve(data)}
      worker.onerror=event=>{stop();reject(new Error(event.message||'DICOM 缓存进程异常'))}
      worker.postMessage({files:Array.from(files),metadata,geometry,frameIndex,directory,name})
    })
    entry={name,bytes:geometry.dimensions.reduce((n,v)=>n*v,4),active:0,cancel:()=>cancel(),ready};stages.set(key,entry)
    void ready.catch(()=>{if(stages.get(key)===entry)stages.delete(key)})
  }
  const current=entry;current.active++;stages.delete(key);stages.set(key,current)
  try{
    const output=await new Promise<Awaited<Stage['ready']>>((resolve,reject)=>{
      const abort=()=>reject(new DOMException('Cancelled','AbortError'));signal.addEventListener('abort',abort,{once:true})
      current.ready.then(value=>{signal.removeEventListener('abort',abort);resolve(value)},error=>{signal.removeEventListener('abort',abort);reject(error)})
    })
    if(signal.aborted)throw new DOMException('Cancelled','AbortError')
    current.file=output.file;current.cancel=()=>{}
    current.sessionReady??=import('./loadVolume').then(({createReadingSession})=>{if(stages.get(key)!==current)throw new DOMException('Cancelled','AbortError');return current.session=createReadingSession({image:{file:output.file},masks:[]})})
    const session=await current.sessionReady,data=await session.load({...options,frameIndex:0},signal)
    return{...data,frameIndex,volumeCount:geometry.volumes.length,...(output.windowLow!==undefined?{windowLow:output.windowLow,windowHigh:output.windowHigh!}:{})}
  }finally{current.active--;trim()}
}
