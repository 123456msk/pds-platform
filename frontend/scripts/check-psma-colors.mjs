// Check the actual reader watchers so switching PET presentation also redraws the MRI overlay.
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'
import { build, transform } from 'esbuild'

const root = fileURLToPath(new URL('../', import.meta.url))
const library = await build({stdin:{contents:`
  export {reactive,computed,ref,watch,watchEffect,nextTick,effectScope} from 'vue'
  export {toNativePetIndex} from './src/api/psmaRegion'
  export * from './src/utils/reading/psmaPresentation'
  export {PET_HEAT_COLORS} from './src/utils/reading/colorMaps'
`,resolveDir:root},bundle:true,write:false,format:'iife',globalName:'helpers',platform:'browser',target:'es2022'})
const context = vm.createContext({window:{},document:{hidden:false,addEventListener(){}},URLSearchParams,AbortController,
  Intl,Uint8Array,Uint8ClampedArray,Float64Array})
vm.runInContext(library.outputFiles[0].text,context)
Object.assign(context,context.helpers)
const {reactive,effectScope,nextTick,PET_HEAT_COLORS} = context.helpers
const identity = [[1,0,0,0],[0,1,0,0],[0,0,1,0],[0,0,0,1]]
const props = reactive({
  metadata:{width:2,height:1,spacing:[1,1],slices:[0],mri_window:[0,255],mri_full_fov:true,
    mri_overlay_available:true,mri_overlay_offset:[0,0,0],pet_full_fov:true,empty_signal:false,pet_range:[0,100],
    pet_full_range:[0,200],native_pet:{width:2,height:1,spacing:[1,1],slices:[0],range:[0,200],
      affine_lps:identity,mri_to_pet_index:identity}},
  frame:{slice:0,mri:new Float64Array([100,150]),pet:new Float64Array([0,75]),
    mask:new Uint8Array([1,1]),support:new Uint8Array([1,1])},
  petFrame:{slice:0,pixels:new Float64Array([0,75]),window:[0,50]},slice:0,petSlice:0,targets:[],
})
context.defineProps=()=>props
context.defineEmits=()=>()=>{}
const component=await readFile(new URL('../src/components/PsmaRegionViewer.vue',import.meta.url),'utf8')
const script=component.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1].replace(/^import .*$/gm,'')
const setup=(await transform(script+'\nglobalThis.reader={originalPet,heatmapCanvas,petCanvas,displayRange,ramp}',{loader:'ts',target:'es2022'})).code
const scope=effectScope()
scope.run(()=>vm.runInContext(setup,context))
function canvas(){
  const output={pixels:undefined}
  return Object.assign(output,{width:0,height:0,getContext:()=>({
    createImageData:(w,h)=>({data:new Uint8ClampedArray(w*h*4)}),
    putImageData:image=>{output.pixels=image.data.slice()},
  })})
}
const mri=canvas(),pet=canvas(),reader=context.reader
reader.heatmapCanvas.value=mri
reader.petCanvas.value=pet
await nextTick()
assert.deepEqual(Array.from(mri.pixels),Array.from(pet.pixels),'pseudocolor matches for equal mapped/native values')
const pseudo=Array.from(mri.pixels)
reader.originalPet.value=true
await nextTick()
assert.deepEqual(Array.from(reader.displayRange.value),[0,50])
assert.deepEqual(Array.from(mri.pixels),Array.from(pet.pixels),'original presentation redraws both canvases with one range and LUT')
assert.deepEqual(Array.from(mri.pixels.slice(0,3)),Array.from(PET_HEAT_COLORS.slice(0,3)))
assert.notDeepEqual(Array.from(mri.pixels),pseudo)
reader.originalPet.value=false
await nextTick()
assert.deepEqual(Array.from(mri.pixels),pseudo,'switching back restores the uptake colors')
scope.stop()
console.log('PASS: MRI and native PET share colors and intensity range in both display modes, and switching redraws both.')
