import type { ProstateSliceRange, ReadingSource, VoxelChange } from '../../api/reading'
import { randomId } from '../randomId'
import type { Vec3 } from './types'
import { getMaskDraft, LEGACY_MASK_ID } from './maskDrafts'
import { releaseNiftiFile } from './niftiCache'
import { getReadingCacheScope, stagedReadingCacheKey } from './loadVolume'
import type { SliceEditSnapshot } from './sliceEditHistory'
import { externalGeometry, getExternalEdits, getExternalMaskEdits, snapshotExternalMaskEdits, restoreExternalMaskEdits, clearBakedExternalEdits } from './externalMasks'
import { MASK_WORK_DIRECTORY, maskFileState, maskWorkingSource, registerMaskWorkFile, commitMaskFileOperation, releaseMaskWorkFiles, ensureMaskWorkspace, isMaskFileStateCurrent } from './maskFiles'
import { readingSourceTransport } from './sourceTransport'
import { headToFootAxis } from './headToFoot'

const merge=(saved:VoxelChange[],draft:VoxelChange[])=>[...new Map([...saved,...draft].map(change=>[change.index,change.label]))].map(([index,label])=>({index,label}))
const movedRanges = new WeakMap<File, { sequence: number; range: ProstateSliceRange }>()
let moveSequence = 0
export function movedMaskRange(state: ReturnType<typeof maskFileState>) {
  let latest: ReturnType<typeof movedRanges.get>
  for (const [id, file] of state.files) {
    if (state.savedFiles.get(id) === file) continue
    const move = movedRanges.get(file)
    if (move && (!latest || move.sequence > latest.sequence)) latest = move
  }
  return latest?.range
}
export function movingMaskIds(source: ReadingSource, selected: string | readonly string[]) {
  if (!source.editable) throw new Error('当前影像不可编辑')
  const ids = typeof selected === 'string' ? [selected] : [...new Set(selected)]
  const available = new Set(source.masks.map(mask => mask.id || mask.zone))
  if (!ids.length || ids.some(id => !available.has(id))) throw new Error('请选择要平移的掩膜')
  return ids
}
async function produce(source:ReadingSource,ids:string[],delta:Vec3,state:ReturnType<typeof maskFileState>,onProgress?:(value:number)=>void,displayCounts?:number[]){
  const buffered = typeof navigator.storage?.getDirectory !== 'function'
  if (!buffered) await ensureMaskWorkspace()
  if(!isMaskFileStateCurrent(source.id,state))throw new DOMException('掩膜处理已取消','AbortError')
  const geometry=await externalGeometry(source),legacy=!source.masks.some(mask=>mask.id),working=maskWorkingSource(source)
  if(!geometry.verified)throw new Error('影像缺少明确的空间坐标或单位，无法安全保存或移动掩膜')
  for(const mask of working.masks.filter(mask=>ids.includes(mask.id||mask.zone))){
    const other=await externalGeometry({...source,image:mask,masks:[]})
    if(!other.verified||other.dimensions.some((n,a)=>n!==geometry.dimensions[a])||other.spacing.some((n,a)=>Math.abs(n-geometry.spacing[a])>.001)||other.origin.some((n,a)=>Math.abs(n-geometry.origin[a])>.01)||other.direction.some((n,a)=>Math.abs(n-geometry.direction[a])>.001))throw new Error(`${mask.label} 与原影像空间不一致，未保存或移动`)
  }
  if(!isMaskFileStateCurrent(source.id,state))throw new DOMException('掩膜处理已取消','AbortError')
  const changes=legacy?merge(getExternalEdits(source),getMaskDraft(source.id,LEGACY_MASK_ID).history.getChanges()):[]
  const maskChanges=Object.fromEntries(ids.map(id=>[id,merge(getExternalMaskEdits(source,id),getMaskDraft(source.id,id).history.getChanges())]))
  if(!isMaskFileStateCurrent(source.id,state))throw new DOMException('掩膜处理已取消','AbortError')
  const signal=state.lifecycle.signal,paths=ids.map(()=>`${Date.now()}-${randomId()}.nii`),stageKeys=ids.map(()=>'mask-move-'+randomId())
  const sharedStages = Object.fromEntries(working.masks.filter(mask => ids.includes(mask.id || mask.zone))
    .map(mask => [mask.id || mask.zone, buffered ? undefined : stagedReadingCacheKey(mask)]))
  return new Promise<{files:{id:string;file:File;path:string}[];movedVoxels:number;clippedVoxels:number;glandExtent?:ProstateSliceRange}>((resolve,reject)=>{
    const worker=new Worker(new URL('./maskMove.worker.ts',import.meta.url),{type:'module'})
    let settled=false
    const removePartial=async()=>{await Promise.all(stageKeys.map(key=>releaseNiftiFile(key,buffered).catch(()=>{})));if(buffered)return;try{const dir=await(await navigator.storage.getDirectory()).getDirectoryHandle(MASK_WORK_DIRECTORY);for(const path of paths)await dir.removeEntry(path).catch(()=>{})}catch{/* Output directory may not have been created. */}}
    const stop=()=>{clearTimeout(timer);signal.removeEventListener('abort',cancel);worker.terminate()}
    const fail=(error:unknown)=>{if(settled)return;settled=true;stop();void removePartial();reject(error)}
    const cancel=()=>fail(new DOMException('掩膜处理已取消','AbortError'))
    const timer=setTimeout(()=>fail(new Error('掩膜处理超时，请重试')),600000)
    signal.addEventListener('abort',cancel,{once:true})
    if(signal.aborted){cancel();return}
    worker.onmessage=({data})=>{
      if(data.progress!==undefined){onProgress?.(data.progress);return}
      if(settled)return
      if(data.error){
        if(data.error==='SESSION_EXPIRED')window.dispatchEvent(new CustomEvent('pds:session-expired',{detail:'expired'}))
        fail(new Error(data.error==='SESSION_EXPIRED'?'登录已过期，请重新登录':data.error));return
      }
      settled=true;stop()
      if(!buffered)for(const output of data.files)registerMaskWorkFile(source.id,output.file,output.path)
      resolve(data)
    }
    worker.onerror=event=>fail(new Error(event.message||'掩膜处理器启动失败'))
    try{worker.postMessage({source:readingSourceTransport(working),geometry,axialAxis:headToFootAxis(source.image.geometry)?.axis,displayCounts,ids:[...ids],delta:[...delta],paths,stageKeys,sharedStages,changes,maskChanges,directory:MASK_WORK_DIRECTORY,buffered,cacheScope:getReadingCacheScope()})}catch(error){fail(error)}
  })
}
/** Disk-backed whole-mask transaction; undo retains File handles and only existing brush deltas. */
export async function translateMask(source:ReadingSource,selected:string|readonly string[],delta:Vec3,onProgress?:(value:number)=>void,displayRange?:ProstateSliceRange){
  if(source.masks.some(mask=>!mask.id)){
    if(getExternalEdits(source).length||getMaskDraft(source.id,LEGACY_MASK_ID).history.getChanges().length)throw new Error('请先保存旧版分区草稿为新版本，再单独移动掩膜')
    source={...source,masks:source.masks.map(mask=>({...mask,id:mask.id||mask.zone}))}
  }
  const state=maskFileState(source.id)
  if(state.busy.value)throw new Error('正在处理掩膜，请稍候')
  if(!delta.some(Boolean)){state.preview.value=null;return{movedVoxels:0,clippedVoxels:0}}
  const ids=movingMaskIds(source,selected),legacy=!source.masks.some(mask=>mask.id),draftIds=legacy?[LEGACY_MASK_ID]:ids
  const snapshots=draftIds.map(id=>({id,snapshot:getMaskDraft(source.id,id).history.snapshot()})),saved=snapshotExternalMaskEdits(source,ids)
  state.busy.value=true
  let produced:File[]=[]
  try{
    const counts = displayRange?.occupied_counts?.slice()
    if (counts && displayRange) {
      // Unmoved layers retain their independent brush history after this operation.
      for (const mask of source.masks) {
        const id = mask.id || mask.zone, history = getMaskDraft(source.id, id).history
        if (ids.includes(id) || !history.dirty) continue
        const edits = history.occupancyChanges(source.image.shape as Vec3, displayRange.axis)
        for (let i = 0; i < counts.length; i++) counts[i] = Math.max(0, counts[i]! - edits.additions[i]! + edits.removals[i]!)
      }
    }
    const output=await produce(source,ids,delta,state,onProgress,counts)
    produced=output.files.map(item=>item.file)
    if(!isMaskFileStateCurrent(source.id,state))throw new DOMException('掩膜处理已取消','AbortError')
    if (output.glandExtent) {
      const move = { sequence: ++moveSequence, range: output.glandExtent }
      for (const file of produced) movedRanges.set(file, move)
    }
    let after:{id:string;snapshot:SliceEditSnapshot}[]=snapshots.map(item=>({id:item.id,snapshot:{baseline:new Map(),values:new Map(),undo:[],redo:[]}}))
    const memoryBytes=snapshots.reduce((sum,item)=>sum+(item.snapshot.values.size+item.snapshot.baseline.size)*48+[...item.snapshot.undo,...item.snapshot.redo].reduce((s,step)=>s+step.length*32,0),0)+[...saved.masks.values()].reduce((sum,map)=>sum+map.size*48,0)+saved.legacy.size*48
      +(typeof navigator.storage?.getDirectory==='function'?0:produced.reduce((sum,file)=>sum+file.size,0))
    commitMaskFileOperation(source.id,new Map(output.files.map(item=>[item.id,item.file])),{
      memoryBytes,
      undo(){after=draftIds.map(id=>({id,snapshot:getMaskDraft(source.id,id).history.snapshot()}));restoreExternalMaskEdits(source,saved);for(const item of snapshots){const draft=getMaskDraft(source.id,item.id);draft.history.restore(item.snapshot);draft.revision.value++}},
      redo(){clearBakedExternalEdits(source,ids,legacy);for(const item of after){const draft=getMaskDraft(source.id,item.id);draft.history.restore(item.snapshot);draft.revision.value++}},
    })
    return{movedVoxels:output.movedVoxels,clippedVoxels:output.clippedVoxels}
  }finally{releaseMaskWorkFiles(produced);state.busy.value=false;state.preview.value=null}
}
/** Bake current brush edits for the patient multipart revision without changing the viewport baseline. */
export async function editedPatientMaskFiles(source:ReadingSource){
  const ids=source.masks.map(mask=>mask.id||mask.zone)
  const state = maskFileState(source.id)
  // The move already wrote full-resolution, aligned files. A later brush edit
  // still needs baking, including any saved edits retained over those files.
  const moved = ids.map(zone => ({ zone, file: state.files.get(zone) }))
  if (moved.length && source.masks.every(mask => mask.id) && moved.every((item): item is { zone: string; file: File } =>
    !!item.file && !getMaskDraft(source.id, item.zone).history.getChanges().length)) {
    return moved
  }
  const output = await produce(source,ids,[0,0,0],state)
  if(!isMaskFileStateCurrent(source.id,state)){releaseMaskWorkFiles(output.files.map(item=>item.file));throw new DOMException('掩膜处理已取消','AbortError')}
  return output.files.map(item=>({zone:item.id,file:item.file}))
}

/** A disk-backed, full-resolution snapshot; caller releases the File leases after writing. */
export async function bakeEditedMaskFiles(source:ReadingSource){
  const ids=source.masks.map(mask=>mask.id||mask.zone)
  if(!ids.length)return[]
  const state=maskFileState(source.id),output=await produce(source,ids,[0,0,0],state)
  if(!isMaskFileStateCurrent(source.id,state)){releaseMaskWorkFiles(output.files.map(item=>item.file));throw new DOMException('掩膜处理已取消','AbortError')}
  return output.files.map(item=>({id:item.id,file:item.file}))
}
