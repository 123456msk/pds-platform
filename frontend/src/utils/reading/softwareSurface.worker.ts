import type { ReadingVolume } from './types'
const corners = [
  [[0,0,0],[0,0,1],[0,1,1],[0,1,0]], [[1,0,0],[1,1,0],[1,1,1],[1,0,1]],
  [[0,0,0],[1,0,0],[1,0,1],[0,0,1]], [[0,1,0],[0,1,1],[1,1,1],[1,1,0]],
  [[0,0,0],[0,1,0],[1,1,0],[1,0,0]], [[0,0,1],[1,0,1],[1,1,1],[0,1,1]],
]
self.onmessage = ({ data }: MessageEvent<{ volume: ReadingVolume; visibleIds: string[]; colors: Record<string,string>; zones: string[] }>) => {
  const v = data.volume, dims = v.dimensions
  const hex = (s: string) => { const n = parseInt(s.replace('#',''),16); return [n>>16&255,n>>8&255,n&255] }
  const layers = v.labels
    ? [1,2,3].filter(label => data.zones.includes(['','wg','pz','tz'][label]) || data.zones.includes('wg')).map(label => ({ id:['','wg','pz','tz'][label],pixels:v.labels!, label, color:hex(data.zones.includes(['','wg','pz','tz'][label]) ? data.colors[['','wg','pz','tz'][label]] || ['','#30c299','#49a0ff','#f4b139'][label] : data.colors.wg || '#30c299') }))
    : v.maskLayers?.filter(layer => data.visibleIds.includes(layer.id)).map(layer => ({ id:layer.id,pixels: layer.pixels, label: 1, color: hex(data.colors[layer.id] || '#49a0ff') })) ?? []
  function build(step: number) {
    const positions: number[] = [], colors: number[] = [],faceIds:string[]=[]; let count = 0
    for (const layer of layers) {
      const at = (x:number,y:number,z:number) => x>=0&&y>=0&&z>=0&&x<dims[0]&&y<dims[1]&&z<dims[2]&&layer.pixels[x+dims[0]*(y+dims[1]*z)]===layer.label
      for(let z=0;z<dims[2];z+=step)for(let y=0;y<dims[1];y+=step)for(let x=0;x<dims[0];x+=step){
        if(!at(x,y,z))continue
        for(let face=0;face<6;face++){
          const neighbor=[x,y,z];neighbor[Math.floor(face/2)]+=face%2?step:-step
          if(at(neighbor[0],neighbor[1],neighbor[2]))continue
          if(++count>8000)return null
          const low=[x-.5,y-.5,z-.5],size=[Math.min(step,dims[0]-x),Math.min(step,dims[1]-y),Math.min(step,dims[2]-z)]
          for(const corner of corners[face]){
            const ijk=low.map((value,i)=>(value+corner[i]*size[i])*v.spacing[i])
            for(let w=0;w<3;w++)positions.push(v.origin[w]+ijk[0]*v.direction[w]+ijk[1]*v.direction[3+w]+ijk[2]*v.direction[6+w])
          }
          colors.push(...layer.color)
          faceIds.push(layer.id)
        }
      }
    }
    return {positions:new Float32Array(positions),colors:new Uint8Array(colors),faceIds}
  }
  let step=Math.max(1,Math.ceil(Math.cbrt(dims.reduce((a,b)=>a*b,1)/4_000_000))),result=build(step)
  while(!result&&step<Math.max(...dims)){step*=2;result=build(step)}
  result ||= {positions:new Float32Array(),colors:new Uint8Array(),faceIds:[]}
  self.postMessage(result,{transfer:[result.positions.buffer,result.colors.buffer]})
}
