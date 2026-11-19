import { shallowRef, type ShallowRef } from 'vue'

interface SliceViewState { index:number; frame:number; center:number; width:number; zoom:number; pan:[number,number] }
export type ReadingCrosshair = [number, number, number]
const states=new Map<string,SliceViewState>()
const crosshairs=new Map<string,{point:ShallowRef<ReadingCrosshair|null>;dimensions?:ReadingCrosshair}>()
const versions=new Map<string,number>()
let versionSequence=0,defaultVersion=0
export const sourceViewVersion=(id:string)=>versions.get(id)??defaultVersion
function crosshairState(id:string){
  let state=crosshairs.get(id)
  if(!state){state={point:shallowRef<ReadingCrosshair|null>(null)};crosshairs.set(id,state)}
  return state
}
/** Original voxel IJK, shared by all planes and retained while the source remains open. */
export function getReadingCrosshair(id:string){return crosshairState(id).point}
export function ensureReadingCrosshair(id:string,dimensions:ReadingCrosshair){
  const state=crosshairState(id);state.dimensions=[...dimensions]
  const initial=state.point.value??dimensions.map((size,axis)=>getSliceViewState(id,axis)?.index??Math.floor(size/2)) as ReadingCrosshair
  setReadingCrosshair(id,initial)
  return state.point.value!
}
export function setReadingCrosshair(id:string,point:ReadingCrosshair){
  if(point.some(value=>!Number.isFinite(value)))return
  const state=crosshairState(id),next=point.map((value,axis)=>Math.max(0,Math.min((state.dimensions?.[axis]??Infinity)-1,Math.round(value)))) as ReadingCrosshair
  if(!state.point.value||next.some((value,axis)=>value!==state.point.value![axis]))state.point.value=next
}
export const getSliceViewState=(id:string,axis:number)=>states.get(`${id}:${axis}`)
export function setSliceViewState(id:string,axis:number,state:SliceViewState){states.set(`${id}:${axis}`,state);while(states.size>96)states.delete(states.keys().next().value!)}
export function clearSourceViewStates(id:string){for(const key of states.keys())if(key.startsWith(id+':'))states.delete(key);crosshairs.delete(id);versions.set(id,++versionSequence)}
export function clearReadingViewStates(){states.clear();crosshairs.clear();versions.clear();defaultVersion=++versionSequence}
export function readingViewSnapshot(id:string){
  return {point:crosshairs.get(id)?.point.value??null,planes:[0,1,2].map(axis=>states.get(`${id}:${axis}`)??null)}
}
export function restoreReadingViewSnapshot(id:string,value:unknown){
  if(!value||typeof value!=='object')return
  const snapshot=value as {point?:unknown;planes?:unknown[]}
  if(Array.isArray(snapshot.point)&&snapshot.point.length===3&&snapshot.point.every(Number.isFinite))setReadingCrosshair(id,snapshot.point as ReadingCrosshair)
  if(Array.isArray(snapshot.planes))snapshot.planes.slice(0,3).forEach((item,axis)=>{
    if(!item||typeof item!=='object')return
    const state=item as SliceViewState
    if([state.index,state.frame,state.center,state.width,state.zoom,...(state.pan??[])].every(Number.isFinite)&&state.width>0&&state.zoom>0&&state.pan?.length===2)setSliceViewState(id,axis,{...state,pan:[...state.pan]})
  })
}

// Only navigation settings are retained. File identities include the authenticated session and content revision.
const recentViewsKey = 'pds.reading.recent-views.v1'
function recentViews(): [string, unknown][] {
  try {
    const entries = JSON.parse(localStorage.getItem(recentViewsKey) || '[]')
    return Array.isArray(entries) ? entries.filter(entry => Array.isArray(entry) && entry.length === 2) : []
  } catch { return [] }
}
export function persistRemoteView(id: string, key: string) {
  if (!key) return
  const entries = recentViews().filter(([other]) => other !== key)
  entries.push([key, readingViewSnapshot(id)])
  try { localStorage.setItem(recentViewsKey, JSON.stringify(entries.slice(-32))) } catch { /* Optional navigation history. */ }
}
export function recoverRemoteView(id: string, key: string) {
  if (!key || [0,1,2].some(axis => getSliceViewState(id, axis))) return
  restoreReadingViewSnapshot(id, recentViews().find(([other]) => other === key)?.[1])
}
