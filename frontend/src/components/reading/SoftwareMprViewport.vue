<template>
  <div class="software-mpr" :class="{ 'has-maximized': maximized !== null }">
    <CpuSliceViewport v-for="(axis,index) in axes" :key="axis" :ref="element=>setPlane(element,index)" v-show="maximized === null || maximized === index"
      class="orthogonal-plane" :class="[`plane-${index}`,  { 'is-maximized': maximized === index }]"
      v-bind="props" layout="axial" :slice-axis="axis" :active="active === index" :can-maximize="true" :maximized="maximized === index"
      @activate="activate(index)" @toggle-maximize="toggleMaximize(index)" @group-offset="emit('groupOffset',$event)" @ready="value=>onReady(value,index)" @display="value=>onDisplay(value,index)"
      @pointerenter="hoveredPlane=index;activate(index)" @pointerleave="hoveredPlane===index&&(hoveredPlane=-1)" @probe="value=>onProbe(value,index)"
      @position="value=>index===0&&presented&&emit('position',value)" @changed="emit('changed',$event)" @error="message=>index===0&&emit('error',message)" @notice="emit('notice',$event)" @loading="value=>onLoading(value,index)" />
    <SoftwareMaskSurface ref="surface" v-show="maximized === null || maximized === 3" class="surface-plane" :class="{ 'is-maximized': maximized === 3 }"
      :source="source" :revision="maskRevision" :opacity="opacity" :visible-zones="visibleZones" :visible-mask-ids="visibleMaskIds" :mask-colors="maskColors"
      :active="active === 3" :maximized="maximized === 3" @activate="activate(3)" @toggle-maximize="toggleMaximize(3)" />
  </div>
</template>
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ProstateSliceRange, ReadingSource } from '../../api/reading'
import type { ReadingPreview, ReadingProbe } from '../../utils/reading/types'
import { getMaskDraft, LEGACY_MASK_ID } from '../../utils/reading/maskDrafts'
import type { ReadingCrosshair } from '../../utils/reading/readingViewState'
import CpuSliceViewport from './CpuSliceViewport.vue'
import SoftwareMaskSurface from './SoftwareMaskSurface.vue'
import { sourceRevision } from '../../utils/reading/sourceRevision'
const props=defineProps<{source:ReadingSource|null;moveGroupIds?:string[];prostateRange?:ProstateSliceRange|null;layout:'axial'|'mpr';tool:'navigate'|'pan'|'zoom'|'window'|'brush'|'erase'|'mask-move';zone:1|2|3;brushSize:number;opacity:number;visibleZones:string[];selectedMaskId?:string;visibleMaskIds?:string[];maskColors?:Record<string,string>;showGrid?:boolean;colorMap?:'grayscale'|'pet-hot';orientationVerified?:boolean;nativeAxes?:[0|1|2,0|1|2,0|1|2]}>()
type Ready={slices:number;index:number;min:number;max:number;volumeCount:number;frameIndex:number;windowCenter:number;windowWidth:number;planeTitle:string;preview?:ReadingPreview;editableAvailable:boolean;mode:'volume'|'slice'}
type Display={windowCenter:number;windowWidth:number;planeTitle:string}
type Active={id:'axial'|'coronal'|'sagittal'|'surface';axis?:0|1|2}
const emit=defineEmits<{groupOffset:[delta:[number,number,number]];ready:[value:Ready];display:[value:Display];position:[index:number];changed:[dirty:boolean];error:[message:string];notice:[message:string];loading:[busy:boolean];active:[value:Active];probe:[value:ReadingProbe]}>()
const axes=computed(()=>props.nativeAxes?[props.nativeAxes[2],props.nativeAxes[1],props.nativeAxes[0]] as const:[2,1,0] as const)
const planes:(InstanceType<typeof CpuSliceViewport>|null)[]=[null,null,null]
const active=ref(0),hoveredPlane=ref(-1),maximized=ref<number|null>(null),surface=ref<InstanceType<typeof SoftwareMaskSurface>>()
const presented=ref(false)
let syncing=false,primary:Ready|undefined
let dwiFrame: number | undefined
const dwiPlaneFrames: (number | undefined)[] = []
function setPlane(value:unknown,index:number){planes[index]=value as InstanceType<typeof CpuSliceViewport>|null}
function activate(index:number){active.value=index;emit('active',{id:(['axial','coronal','sagittal','surface'] as const)[index],axis:index<3?axes.value[index]:undefined})}
function toggleMaximize(index:number){activate(index);maximized.value=maximized.value===index?null:index}
function restoreLayout(){maximized.value=null}
function keydown(event:KeyboardEvent){if(event.key==='Escape'&&maximized.value!==null){restoreLayout();event.preventDefault()}}
function onReady(value:Ready,index:number){
  const dwi = props.source?.kind === 'dwi'
  if (dwi) {
    dwiPlaneFrames[index] = value.frameIndex
    if (dwiFrame !== undefined && dwiFrame !== value.frameIndex) {
      planes[index]?.setFrame(dwiFrame)
      return
    }
    if (index === 0 && dwiFrame === undefined) setFrame(value.frameIndex)
  }
  if(index===0){
    const frameChanged = dwi && primary?.frameIndex !== value.frameIndex
    primary=value
    presented.value=true
    emit('ready',value)
    if (frameChanged) {
      syncing = true
      planes.forEach((plane, planeIndex) => {
        if (planeIndex > 0 && dwiPlaneFrames[planeIndex] === value.frameIndex) plane?.setWindow(value.windowCenter, value.windowWidth)
      })
      syncing = false
    }
  } else if(primary && (!dwi || primary.frameIndex === value.frameIndex)) {
    syncing=true
    planes[index]?.setWindow(primary.windowCenter,primary.windowWidth)
    syncing=false
  }
}
function setFrame(index:number){
  if (props.source?.kind === 'dwi') dwiFrame = index
  planes.forEach(plane => plane?.setFrame(index))
}
function onLoading(value:boolean,index:number){if(index===0)emit('loading',value)}
function onProbe(value:ReadingProbe,index:number){if(presented.value&&index===(hoveredPlane.value>=0?hoveredPlane.value:active.value))emit('probe',value)}
function onDisplay(value:Display,index:number){if(syncing)return;syncing=true;planes.forEach((plane,i)=>{if(i!==index)plane?.setWindow(value.windowCenter,value.windowWidth)});syncing=false;if(primary){primary.windowCenter=value.windowCenter;primary.windowWidth=value.windowWidth}emit('display',value)}
function setWindow(center:number,width:number){if(primary){primary.windowCenter=center;primary.windowWidth=width}syncing=true;planes.forEach(plane=>plane?.setWindow(center,width));syncing=false;emit('display',{windowCenter:center,windowWidth:width,planeTitle:primary?.planeTitle??'轴位'})}
const maskRevision=computed(()=>props.source?props.source.masks.reduce((sum,mask)=>sum+getMaskDraft(props.source!.id,mask.id||LEGACY_MASK_ID).revision.value,0):0)
watch(()=>props.source?sourceRevision(props.source):'',()=>{primary=undefined;dwiFrame=undefined;dwiPlaneFrames.length=0;presented.value=false;maximized.value=null;activate(0)},{flush:'sync'})
onMounted(()=>{window.addEventListener('keydown',keydown);activate(0)})
onBeforeUnmount(()=>window.removeEventListener('keydown',keydown))
defineExpose({setSlice:(index:number)=>planes[0]?.setSlice(index),scrollSlice:(delta:number)=>active.value<3&&planes[active.value]?.scrollSlice(delta),getCrosshair:()=>planes[0]?.getCrosshair()??null,setCrosshair:(point:ReadingCrosshair)=>planes[0]?.setCrosshair(point),setWindow,setFrame,autoWindow:()=>(planes[active.value] ?? planes[0])?.autoWindow(),reset:()=>active.value===3?surface.value?.reset():planes[active.value]?.reset(),restoreLayout,undo:()=>planes[active.value===3?0:active.value]?.undo(),redo:()=>planes[active.value===3?0:active.value]?.redo(),getChanges:()=>planes[0]?.getChanges()??[],getMaskChanges:()=>planes[0]?.getMaskChanges()??{},markSaved:(id?:string)=>planes[0]?.markSaved(id)})
</script>
<style scoped>
.software-mpr{position:relative}
.software-mpr{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:repeat(2,minmax(0,1fr));width:100%;height:100%;min-height:300px;background:#070d16;overflow:hidden;gap:1px}.orthogonal-plane{min-width:0;min-height:0!important}.plane-0{grid-column:1;grid-row:1}.plane-1{grid-column:1;grid-row:2}.plane-2{grid-column:2;grid-row:2}.surface-plane{grid-column:2;grid-row:1;min-width:0;min-height:0}.has-maximized .is-maximized{grid-column:1 / -1;grid-row:1 / -1}.plane-1 :deep(.plane-title){background:#133025;color:#6eaa89}.plane-1 :deep(.plane-position){accent-color:#62b88d}.plane-2 :deep(.plane-title){background:#302a16;color:#b8a75f}.plane-2 :deep(.plane-position){accent-color:#d0b953}.orthogonal-plane.is-active :deep(.plane-title){color:#fff;box-shadow:inset 0 0 0 99px #ffffff18}
</style>
