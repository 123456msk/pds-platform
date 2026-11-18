<template>
  <div ref="container" class="software-surface" :class="{ 'is-active': active && hovered }" @pointerenter="hovered = true; emit('activate')" @pointerleave="hovered = false" @pointerdown.capture="emit('activate')">
    <div class="surface-title">3D 掩膜视图<span class="surface-actions"><button type="button" @click="reset">重置</button><button type="button" class="maximize-window" :aria-label="maximized ? '还原四窗口' : '放大当前窗口'" :title="maximized ? '还原四窗口' : '放大当前窗口'" @click="emit('toggleMaximize')">{{ maximized ? '⊡' : '⛶' }}</button></span></div>
    <canvas ref="canvas" @contextmenu.prevent @pointerdown="down" @pointermove="move" @pointerup="up" @pointercancel="up" @lostpointercapture="up" @wheel.prevent="wheel" />
    <div v-if="!positions.length" class="surface-empty">{{ busy ? '正在生成掩膜表面…' : message || '添加 mask 后显示三维表面' }}</div>
    <span v-else-if="busy" class="surface-busy">正在更新…</span>
    <div class="surface-hint">左键旋转 · 滚轮缩放 · 右键平移</div>
  </div>
</template>
<script setup lang="ts">
import { computed,onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type { ReadingSource } from '../../api/reading'
import { createStagedReadingSession, type ReadingSession } from '../../utils/reading/loadVolume'
import { applyExternalEdits } from '../../utils/reading/externalMasks'
import { sourceMaskChanges, LEGACY_MASK_ID } from '../../utils/reading/maskDrafts'
import { maskFileState,maskWorkingSource,type MaskMovePreview } from '../../utils/reading/maskFiles'
import { sourceRevision } from '../../utils/reading/sourceRevision'
const props=defineProps<{source:ReadingSource|null;revision:number;opacity:number;visibleZones:string[];visibleMaskIds?:string[];maskColors?:Record<string,string>;active?:boolean;maximized?:boolean}>()
const emit=defineEmits<{activate:[];toggleMaximize:[];settled:[];progress:[loadedBytes:number]}>()
const hovered=ref(false)
const container=ref<HTMLDivElement>(),canvas=ref<HTMLCanvasElement>(),busy=ref(false),message=ref(''),positions=shallowRef<Float32Array>(new Float32Array())
const fileState=computed(()=>props.source?maskFileState(props.source.id):null)
let colors:Uint8Array=new Uint8Array(),center=[0,0,0],radius=1,yaw=.45,pitch=-.3,zoom=1,pan=[0,0]
let faceIds:string[]=[],nativeSpacing=[1,1,1],direction=[1,0,0,0,1,0,0,0,1],loadedRevision=-1,meshRevision=-1,pendingMove:MaskMovePreview|null=null
let session:ReadingSession|null=null,controller:AbortController|null=null,worker:Worker|null=null,observer:ResizeObserver|null=null
let mounted=false,serial=0,timer=0,request=0,sourceId='',sourceKey='',drag:{id:number;x:number;y:number;pan:boolean}|null=null
function schedule(){window.clearTimeout(timer);timer=window.setTimeout(()=>{void build()},260)}
function settled(){busy.value=false;draw();emit('settled')}
async function build(){
  const source=props.source,id=++serial;controller?.abort();worker?.terminate();worker=null
  if(!source?.masks.length){session?.dispose();session=null;sourceId='';sourceKey='';positions.value=new Float32Array();message.value='';settled();return}
  const fileRevision=fileState.value?.revision.value??0
  const key=sourceRevision(source)
  controller=new AbortController();busy.value=true;message.value=''
  try{
    if(source.id!==sourceId||key!==sourceKey||fileRevision!==loadedRevision){session?.dispose();const working=maskWorkingSource(source);session=createStagedReadingSession({image:working.masks[0],masks:working.masks});if(source.id!==sourceId||key!==sourceKey){positions.value=new Float32Array();pendingMove=null;reset()}sourceId=source.id;sourceKey=key;loadedRevision=fileRevision}
    const volume=await session!.load({mode:'volume',frameIndex:0,maxPixelBytes:24*1024*1024,maxTextureDimension:512},controller.signal,progress=>{
      if(mounted&&id===serial)emit('progress',progress.loaded)
    })
    if(!mounted||id!==serial)return
    applyExternalEdits(source,volume)
    nativeSpacing=volume.spacing.map((value,axis)=>value/(volume.preview?.strides[axis]??1));direction=[...volume.direction]
    for(const [maskId,changes]of Object.entries(sourceMaskChanges(source.id))){
      const target=maskId===LEGACY_MASK_ID?volume.labels:volume.maskLayers?.find(layer=>layer.id===maskId)?.pixels
      if(!target)continue
      const [nx,ny]=volume.originalDimensions,strides=volume.preview?.strides??[1,1,1]
      for(const change of changes){const ijk=[change.index%nx,Math.floor(change.index/nx)%ny,Math.floor(change.index/(nx*ny))];if(ijk.some((v,a)=>v%strides[a]))continue;const p=ijk.map((v,a)=>v/strides[a]);target[p[0]+volume.dimensions[0]*(p[1]+volume.dimensions[1]*p[2])]=change.label}
    }
    const current=new Worker(new URL('../../utils/reading/softwareSurface.worker.ts',import.meta.url),{type:'module'});worker=current
    current.onmessage=({data}:MessageEvent<{positions:Float32Array;colors:Uint8Array;faceIds:string[]}>)=>{
      current.terminate();if(id!==serial||!mounted)return
      worker=null;positions.value=data.positions;colors=data.colors;faceIds=data.faceIds;meshRevision=fileRevision;pendingMove=null
      if(!data.positions.length){message.value='当前可见图层没有掩膜';settled();return}
      const low=[Infinity,Infinity,Infinity],high=[-Infinity,-Infinity,-Infinity]
      for(let i=0;i<data.positions.length;i++) {const axis=i%3;low[axis]=Math.min(low[axis],data.positions[i]);high[axis]=Math.max(high[axis],data.positions[i])}
      center=low.map((v,a)=>(v+high[a])/2);radius=Math.max(1,Math.hypot(...low.map((v,a)=>high[a]-v))/2);settled()
    }
    current.onerror=()=>{current.terminate();if(id===serial){worker=null;message.value='无法显示当前掩膜表面';settled()}}
    // All DTO arrays are ordinary objects; Vue proxies never cross the worker boundary.
    const dto={...volume,dimensions:[...volume.dimensions],originalDimensions:[...volume.originalDimensions],spacing:[...volume.spacing],origin:[...volume.origin],direction:[...volume.direction],pixels:new Uint8Array(),maskLayers:volume.labels?undefined:volume.maskLayers,preview:undefined}
    // Session loads own their editable mask arrays. Transfer only these private
    // buffers, never the shared read-only image intensities, to avoid another clone.
    const transfer:Transferable[]=dto.labels?[dto.labels.buffer]:dto.maskLayers?.map(layer=>layer.pixels.buffer)??[]
    current.postMessage({volume:dto,visibleIds:[...(props.visibleMaskIds??source.masks.map(mask=>mask.id||mask.zone))],colors:{...props.maskColors},zones:[...props.visibleZones]},{transfer})
  }catch(error){if(id===serial&&!(error instanceof DOMException&&error.name==='AbortError')){message.value='无法显示当前掩膜表面';settled()}}
}
function requestDraw(){if(!request&&mounted)request=requestAnimationFrame(()=>{request=0;draw()})}
function draw(){
  if(!canvas.value||!container.value)return
  const width=Math.max(1,container.value.clientWidth),height=Math.max(1,container.value.clientHeight-54),ratio=Math.min(devicePixelRatio||1,1.5)
  const pixelWidth=Math.round(width*ratio),pixelHeight=Math.round(height*ratio)
  if(canvas.value.width!==pixelWidth||canvas.value.height!==pixelHeight){canvas.value.width=pixelWidth;canvas.value.height=pixelHeight}
  const ctx=canvas.value.getContext('2d',{alpha:false});if(!ctx)return
  ctx.setTransform(1,0,0,1,0,0);ctx.globalAlpha=1;ctx.fillStyle='#070d16';ctx.fillRect(0,0,canvas.value.width,canvas.value.height);ctx.scale(ratio,ratio)
  const cos=Math.cos(yaw),sin=Math.sin(yaw),cp=Math.cos(pitch),sp=Math.sin(pitch),scale=Math.min(width,height)*.38/radius*zoom
  const faces:{points:number[];depth:number;color:string}[]=[]
  const move=fileState.value?.preview.value??pendingMove,shift=move?[0,1,2].map(row=>move.delta.reduce((sum,value,axis)=>sum+value*nativeSpacing[axis]*direction[axis*3+row],0)):[0,0,0]
  for(let i=0,face=0;i<positions.value.length;i+=12,face++){
    const p:number[]=[]
    const moving=move?.ids.includes(faceIds[face])
    for(let j=0;j<12;j+=3){const x=positions.value[i+j]-center[0]+(moving?shift[0]:0),y=positions.value[i+j+1]-center[1]+(moving?shift[1]:0),z=positions.value[i+j+2]-center[2]+(moving?shift[2]:0),rx=x*cos+y*sin,ry=-x*sin+y*cos;p.push(rx,ry*cp-z*sp,ry*sp+z*cp)}
    const normal=(p[3]-p[0])*(p[7]-p[1])-(p[4]-p[1])*(p[6]-p[0]);if(normal>=0)continue
    const light=.66+.34*Math.min(1,Math.abs(normal)/Math.max(.001,Math.hypot(p[3]-p[0],p[4]-p[1],p[5]-p[2])*Math.hypot(p[6]-p[0],p[7]-p[1],p[8]-p[2])))
    faces.push({points:p,depth:(p[2]+p[5]+p[8]+p[11])/4,color:`rgb(${Math.round(colors[face*3]*light)},${Math.round(colors[face*3+1]*light)},${Math.round(colors[face*3+2]*light)})`})
  }
  faces.sort((a,b)=>b.depth-a.depth);ctx.globalAlpha=props.opacity===0?0:Math.min(1,props.opacity+.35)
  for(const face of faces){ctx.fillStyle=face.color;ctx.beginPath();for(let j=0;j<12;j+=3){const x=width/2+pan[0]+face.points[j]*scale,y=height/2+pan[1]-face.points[j+1]*scale;if(j===0)ctx.moveTo(x,y);else ctx.lineTo(x,y)}ctx.closePath();ctx.fill()}
}
function reset(){yaw=.45;pitch=-.3;zoom=1;pan=[0,0];requestDraw()}
function down(event:PointerEvent){canvas.value?.setPointerCapture(event.pointerId);drag={id:event.pointerId,x:event.clientX,y:event.clientY,pan:event.button!==0};event.preventDefault()}
function move(event:PointerEvent){if(!drag)return;const dx=event.clientX-drag.x,dy=event.clientY-drag.y;if(drag.pan)pan=[pan[0]+dx,pan[1]+dy];else{yaw+=dx*.008;pitch=Math.max(-Math.PI/2,Math.min(Math.PI/2,pitch+dy*.008))}drag.x=event.clientX;drag.y=event.clientY;requestDraw()}
function up(){if(drag&&canvas.value?.hasPointerCapture(drag.id))canvas.value.releasePointerCapture(drag.id);drag=null}
function wheel(event:WheelEvent){zoom=Math.max(.2,Math.min(8,zoom*Math.exp(-event.deltaY/500)));requestDraw()}
watch(()=>[props.source,props.revision,fileState.value?.revision.value,...props.visibleZones,...(props.visibleMaskIds??[]),JSON.stringify(props.maskColors)],schedule)
watch(()=>props.source,()=>{serial++;controller?.abort();worker?.terminate();worker=null},{flush:'sync'})
watch(()=>fileState.value?.preview.value,(move,previous)=>{if(!move&&previous&&(fileState.value?.revision.value??0)!==meshRevision)pendingMove=previous;requestDraw()})
watch(()=>props.opacity,requestDraw)
onMounted(()=>{mounted=true;observer=new ResizeObserver(requestDraw);if(container.value)observer.observe(container.value);schedule()})
onBeforeUnmount(()=>{mounted=false;serial++;window.clearTimeout(timer);controller?.abort();worker?.terminate();observer?.disconnect();if(request)cancelAnimationFrame(request);session?.dispose();positions.value=new Float32Array();colors=new Uint8Array()})
defineExpose({reset})
</script>
<style scoped>
.software-surface{position:relative;overflow:hidden;background:#070d16;border:1px solid #233148}.surface-title{position:absolute;z-index:1;top:0;left:0;right:0;height:28px;display:flex;align-items:center;justify-content:space-between;padding:0 10px;color:#c8b9ed;background:#29213f;font-size:11px;font-weight:600}.surface-title button{border:1px solid #695a89;border-radius:3px;background:transparent;color:#c2b3e8;font-size:10px;cursor:pointer}canvas{position:absolute;top:28px;left:0;width:100%;height:calc(100% - 54px);touch-action:none}.surface-empty{position:absolute;inset:28px 0 26px;display:grid;place-items:center;color:#74869e;font-size:12px;pointer-events:none;padding:20px;text-align:center}.surface-hint{position:absolute;bottom:0;left:0;right:0;height:26px;padding:0 10px;display:flex;align-items:center;color:#75869d;background:#111c29;font-size:10px}.surface-busy{position:absolute;right:10px;top:38px;color:#9baac2;font-size:10px}
.software-surface{box-sizing:border-box}.surface-title{color:#9e8cbc}.software-surface.is-active{border-color:#74c8ff;box-shadow:inset 0 0 0 1px #74c8ff;z-index:1}.software-surface.is-active .surface-title{color:#fff;box-shadow:inset 0 0 0 99px #ffffff18}.surface-actions{display:flex;gap:6px;align-items:center}.surface-title .maximize-window{width:24px;height:22px;font-size:16px;line-height:1}.surface-title button:hover{background:#ffffff20}
</style>
