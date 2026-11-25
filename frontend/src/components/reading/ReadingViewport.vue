<script setup lang="ts">
import { computed, defineAsyncComponent, ref, shallowRef, watch } from 'vue'
import type { ProstateSliceRange, ReadingSource } from '../../api/reading'
import type { ReadingPreview, ReadingProbe, VoxelChange } from '../../utils/reading/types'
import type { ReadingCrosshair } from '../../utils/reading/readingViewState'
import { anatomicalAxes, sourceGeometry, type AnatomicalAxes } from '../../utils/reading/spatialNavigation'
const props=defineProps<{source:ReadingSource|null;prostateRange?:ProstateSliceRange|null;layout:'axial'|'mpr';tool:'navigate'|'pan'|'zoom'|'window'|'brush'|'erase'|'mask-move';zone:1|2|3;brushSize:number;opacity:number;visibleZones:string[];selectedMaskId?:string;visibleMaskIds?:string[];maskColors?:Record<string,string>;showGrid?:boolean;colorMap?:'grayscale'|'pet-hot';sliceAxis?:0|1|2;active?:boolean}>()
type Ready={slices:number;index:number;min:number;max:number;volumeCount:number;frameIndex:number;windowCenter:number;windowWidth:number;planeTitle:string;preview?:ReadingPreview;editableAvailable:boolean;mode:'volume'|'slice'}
type Display={windowCenter:number;windowWidth:number;planeTitle:string}
const emit=defineEmits<{ready:[value:Ready];display:[value:Display];position:[index:number];changed:[dirty:boolean];error:[message:string];notice:[message:string];loading:[busy:boolean];probe:[value:ReadingProbe];active:[value:{id:'axial'|'coronal'|'sagittal'|'surface';axis?:0|1|2}]}>()
interface Controls{setSlice(index:number):void;scrollSlice(delta:number):void;getCrosshair():ReadingCrosshair|null;setCrosshair(point:ReadingCrosshair):void;setWindow(center:number,width:number):void;setFrame(index:number):void;reset():void;restoreLayout?():void;undo():void;redo():void;getChanges():VoxelChange[];getMaskChanges():Record<string,VoxelChange[]>;markSaved(maskId?:string):void}
const inner=ref<Controls>()
const Slice=defineAsyncComponent(()=>import('./CpuSliceViewport.vue')),Mpr=defineAsyncComponent(()=>import('./SoftwareMprViewport.vue'))
const renderer=computed(()=>props.layout==='mpr'?Mpr:Slice)
const nativeAxes=shallowRef<AnatomicalAxes|null>(null),orientationVerified=ref(true)
let geometryVersion=0
watch(()=>props.source,async source=>{
  const version=++geometryVersion
  nativeAxes.value=null
  if(!source){emit('loading',false);return}
  emit('loading',true)
  try { const geometry=await sourceGeometry(source);if(version===geometryVersion){orientationVerified.value=source.image.geometry?.spatial_verified??geometry.verified??false;nativeAxes.value=orientationVerified.value?anatomicalAxes(geometry.direction):[0,1,2]} }
  catch(error){if(version===geometryVersion){emit('error',error instanceof Error?error.message:'无法读取影像空间信息');emit('loading',false)}}
},{immediate:true})
function ready(value:Ready){emit('ready',value)}
function display(value:Display){emit('display',value)}
function position(index:number){emit('position',index)}

defineExpose({setSlice:(index:number)=>inner.value?.setSlice(index),scrollSlice:(delta:number)=>inner.value?.scrollSlice(delta),getCrosshair:()=>inner.value?.getCrosshair()??null,setCrosshair:(point:ReadingCrosshair)=>inner.value?.setCrosshair(point),setWindow:(center:number,width:number)=>inner.value?.setWindow(center,width),setFrame:(index:number)=>inner.value?.setFrame(index),reset:()=>inner.value?.reset(),restoreLayout:()=>inner.value?.restoreLayout?.(),undo:()=>inner.value?.undo(),redo:()=>inner.value?.redo(),getChanges:()=>inner.value?.getChanges()??[],getMaskChanges:()=>inner.value?.getMaskChanges()??{},markSaved:(maskId?:string)=>inner.value?.markSaved(maskId)})
</script>
<template><component v-if="nativeAxes" :is="renderer" ref="inner" v-bind="props" :native-axes="nativeAxes" :orientation-verified="orientationVerified" :slice-axis="props.sliceAxis ?? nativeAxes[2]" @ready="ready" @display="display" @position="position" @changed="emit('changed',$event)" @error="emit('error',$event)" @notice="emit('notice',$event)" @loading="emit('loading',$event)" @probe="emit('probe',$event)" @active="emit('active',$event)" @activate="emit('active',{id:'axial',axis:props.sliceAxis ?? nativeAxes[2]})" /><div v-else class="viewport-placeholder">{{ source ? '正在准备影像…' : '请选择影像' }}</div></template>
<style scoped>.viewport-placeholder{display:grid;place-items:center;flex:1;min-height:0;background:#070d16;color:#7990a9;font-size:12px}</style>
