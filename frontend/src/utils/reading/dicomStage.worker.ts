import { decodeDicomPixelRequest } from './dicomPixelDecoder'
import type { DicomHeader, dicomGeometry } from './externalHeaders'
type Geometry=ReturnType<typeof dicomGeometry>
let cancelled=false
self.onmessage=async({data}:MessageEvent<{files:File[];metadata:DicomHeader[];geometry:Geometry;frameIndex:number;directory:string;name:string;cancel?:boolean}>)=>{
  if(data.cancel){cancelled=true;return}
  let writer:FileSystemWritableFileStream|undefined,root:FileSystemDirectoryHandle|undefined
  try{
    const g=data.geometry,frame=g.volumes[data.frameIndex],h=new Uint8Array(352),v=new DataView(h.buffer)
    if(!g.spatial||g.dimensions.some(n=>n<1||n>32767))throw new Error('DICOM 空间或尺寸无法建立原始精度切片缓存')
    v.setInt32(0,348,true);v.setInt16(40,3,true);g.dimensions.forEach((n,a)=>v.setInt16(42+a*2,n,true));v.setInt16(48,1,true);v.setInt16(70,16,true);v.setInt16(72,32,true);v.setFloat32(76,1,true);g.spacing.forEach((n,a)=>v.setFloat32(80+a*4,n,true));v.setFloat32(108,352,true);v.setFloat32(112,1,true);v.setInt16(254,1,true);h[123]=2;h.set([110,43,49,0],344)
    for(let row=0;row<3;row++){const sign=row<2?-1:1;for(let column=0;column<3;column++)v.setFloat32(280+row*16+column*4,g.direction[column*3+row]*g.spacing[column]*sign,true);v.setFloat32(292+row*16,g.origin[row]*sign,true)}
    root=await(await navigator.storage.getDirectory()).getDirectoryHandle(data.directory,{create:true});const handle=await root.getFileHandle(data.name,{create:true});writer=await handle.createWritable();await writer.write(h)
    let windowLow:number|undefined,windowHigh:number|undefined
    for(let z=0;z<frame.length;z++){
      if(cancelled)throw new DOMException('已取消','AbortError')
      const selection=frame[z],file=data.files[selection.fileIndex],image=await decodeDicomPixelRequest({id:z,source:String(selection.fileIndex),file,frame:selection.frame,syntax:data.metadata[selection.fileIndex].syntax})
      if(image.columns!==g.dimensions[0]||image.rows!==g.dimensions[1]||image.pixels.length!==g.dimensions[0]*g.dimensions[1]||image.pixels.some(value=>!Number.isFinite(value)))throw new Error('DICOM 像素与空间尺寸不一致')
      // The codec already applied the per-frame rescale. Float32 preserves that reader's
      // exact display values; NIfTI slope=1 prevents a second rescale. Originals stay untouched.
      await writer.write(new Uint8Array(image.pixels.buffer) as Uint8Array<ArrayBuffer>)
      if(windowLow===undefined&&Number.isFinite(image.windowCenter)&&Number.isFinite(image.windowWidth)&&image.windowWidth!>0){windowLow=image.windowCenter!-image.windowWidth!/2;windowHigh=image.windowCenter!+image.windowWidth!/2}
    }
    if(cancelled)throw new DOMException('已取消','AbortError')
    await writer.close();writer=undefined;self.postMessage({file:await handle.getFile(),windowLow,windowHigh})
  }catch(error){await writer?.abort().catch(()=>{});if(root)await root.removeEntry(data.name).catch(()=>{});self.postMessage({error:error instanceof Error?error.message:'DICOM 本地缓存失败'})}
}
