import type { ReadingSource } from '../../api/reading'
import { randomId } from '../randomId'
import { dicomDiffusionValues, dicomGeometry, dicomReadingGeometry, dicomSliceProvenance, inferKind, readDicomHeader, readNiftiHeader, type DicomHeader } from './externalHeaders'
import { externalZipFiles } from './externalZip'
import { WORKSPACE_MANIFEST, parseWorkspaceManifest, restoredWorkspaceSource } from './workspaceFormat'

self.onmessage = async ({ data }: MessageEvent<{ files: File[]; cacheDirectory: string; cacheScope?: string }>) => {
  // Returning File references in the same message graph preserves their identity in sources.
  const inputRecords = data.files.map((file, index) => ({ file, index }))
  const sources: ReadingSource[] = [], warnings: string[] = []
  const groups = new Map<string, { files: File[]; headers: DicomHeader[] }>()
  const cacheRecords: { file: File; path: string }[] = []
  let completed = 0, unreadable = 0
  let workspace: { displayStates: Record<string, unknown> } | undefined
  const base = () => ({ id: `local-${randomId()}`, stage: 'original' as const, series_id: 0,
    review_status: 'local', is_current: true, editable: false, masks: [] })
  const progress = (message: string, total = data.files.length) => self.postMessage({ progress: { completed, total, message } })
  const scan = async (file: File) => {
    try {
      if (/\.nii(?:\.gz)?$/i.test(file.name)) {
        const info = await readNiftiHeader(file)
        sources.push({ ...base(), label: file.name.split(/[\\/]/).pop() || file.name, kind: inferKind(file.name),
          image: { url: '', file, name: file.name, ...info } })
      } else {
        const header = await readDicomHeader(file)
        // Different orientations/matrices are separate series even when the source reused a Series UID.
        const key = [header.study, header.uid, header.frameOfReferenceUID, header.width, header.height, header.frames[0]?.orientation.map(v => v.toFixed(3)).join(',')].join('|')
        const group = groups.get(key) || { files: [], headers: [] }
        group.files.push(file); group.headers.push(header); groups.set(key, group)
      }
    } catch (error) {
      unreadable++
      if (warnings.length < 30) warnings.push(`${file.name}：${(error as Error).message}`)
    }
  }
  const restoreWorkspace = async (manifestFile: File, files: Map<string, File>) => {
    if(workspace)throw new Error('请一次打开一个完整工作区')
    const manifest=parseWorkspaceManifest(await manifestFile.text()),restored:ReadingSource[]=[],displayStates:Record<string,unknown>={}
    const get=(path:string,size:number)=>{const file=files.get(path);if(!file||file.size!==size)throw new Error(`工作区文件缺失或大小不符：${path}`);return file}
    for(const record of manifest.sources){
      const originals=record.image.paths.map((path,index)=>get(path,record.image.sizes[index]))
      let image:ReadingSource['image']
      if(record.image.dicom){
        const headers=[];for(const file of originals)headers.push(await readDicomHeader(file))
        const geometry=dicomGeometry(headers),shape=[...geometry.dimensions]
        if(geometry.volumes.length>1)shape.push(geometry.volumes.length)
        image={url:'',name:record.image.name,dicomFiles:originals,shape,spacing:geometry.spacing,geometry:await dicomReadingGeometry(headers,geometry),slice_provenance:dicomSliceProvenance(headers,geometry),diffusion_b_values:dicomDiffusionValues(geometry),volume_count:geometry.volumes.length,byte_size:originals.reduce((sum,file)=>sum+file.size,0),decoded_byte_size:shape.reduce((a,b)=>a*b,4)}
      }else image={url:'',name:record.image.name,file:originals[0],...await readNiftiHeader(originals[0])}
      const masks:ReadingSource['masks']=[]
      for(const item of record.masks){
        const file=get(item.path,item.size),info=await readNiftiHeader(file)
        if(info.volume_count!==1||info.shape.slice(0,3).some((size,axis)=>size!==image.shape[axis]))throw new Error(`${item.label} 与所属影像尺寸不一致`)
        masks.push({url:'',file,name:file.name.split('/').pop()!,id:item.id,zone:item.zone,label:item.label,color:item.color,...info})
      }
      const source=restoredWorkspaceSource(record,image,masks);restored.push(source)
      if(Object.prototype.hasOwnProperty.call(manifest.displayStates,record.id))displayStates[source.id]=manifest.displayStates[record.id]
    }
    sources.push(...restored);workspace={displayStates}
  }
  try {
    const directoryManifest=data.files.find(file=>(file.webkitRelativePath||file.name).split(/[\\/]/).pop()===WORKSPACE_MANIFEST)
    if(directoryManifest){
      const manifestPath=(directoryManifest.webkitRelativePath||directoryManifest.name).replaceAll('\\','/'),prefix=manifestPath.slice(0,-WORKSPACE_MANIFEST.length)
      const files=new Map(data.files.map(file=>[(file.webkitRelativePath||file.name).replaceAll('\\','/'),file]).filter(([path])=>(path as string).startsWith(prefix)).map(([path,file])=>[(path as string).slice(prefix.length),file as File]))
      await restoreWorkspace(directoryManifest,files)
      self.postMessage({result:{sources,warnings,workspace},cacheRecords,inputRecords});return
    }
    for (const file of data.files) {
      progress(`正在读取 ${file.name}`)
      if (/\.zip$/i.test(file.name)) {
        const snapshot = new Map([...groups].map(([key, value]) => [key, { files: [...value.files], headers: [...value.headers] }]))
        const sourceCount = sources.length
        try {
          const archiveFiles=new Map<string,File>()
          for await (const entry of externalZipFiles(file, data.cacheDirectory, data.cacheScope)) {
            if (entry.cachePath) cacheRecords.push({ file: entry.file, path: entry.cachePath })
            archiveFiles.set(entry.file.name,entry.file); progress(`正在扫描 ${file.name}（${entry.index}/${entry.total}）`)
          }
          const manifest=[...archiveFiles].find(([path])=>path.split('/').pop()===WORKSPACE_MANIFEST)
          if(manifest){const prefix=manifest[0].slice(0,-WORKSPACE_MANIFEST.length);await restoreWorkspace(manifest[1],new Map([...archiveFiles].filter(([path])=>path.startsWith(prefix)).map(([path,file])=>[path.slice(prefix.length),file])))}
          else for(const member of archiveFiles.values())await scan(member)
        } catch (error) {
          groups.clear(); for (const [key, value] of snapshot) groups.set(key, value)
          sources.splice(sourceCount)
          warnings.push(`${file.name}：${(error as Error).message}；该 ZIP 未导入，避免使用不完整序列`)
        }
      } else await scan(file)
      completed++; progress(`已扫描 ${completed} / ${data.files.length} 个文件`)
    }
    for (const { files, headers } of groups.values()) {
      try {
        // Stabilize repetition grouping across file picker and ZIP enumeration order.
        const ordered = headers.map((header, index) => ({ header, file: files[index]! })).sort((a, b) => a.header.instance - b.header.instance || a.file.name.localeCompare(b.file.name))
        const orderedHeaders = ordered.map(item => item.header), geometry = dicomGeometry(orderedHeaders), reference = headers[0]!
        const shape = [...geometry.dimensions]
        if (geometry.volumes.length > 1) shape.push(geometry.volumes.length)
        sources.push({ ...base(), label: reference.description || `DICOM · ${reference.uid.slice(-16)}`, kind: reference.kind,
          image: { url: '', dicomFiles: ordered.map(item => item.file), name: reference.description || files[0]!.name,
            shape, spacing: geometry.spacing, geometry:await dicomReadingGeometry(orderedHeaders,geometry), slice_provenance:dicomSliceProvenance(orderedHeaders,geometry), volume_count: geometry.volumes.length, byte_size: files.reduce((sum, file) => sum + file.size, 0),
            diffusion_b_values: dicomDiffusionValues(geometry), decoded_byte_size: shape.reduce((product, value) => product * value, 1) * 4 } })
        if (!geometry.spatial) warnings.push(`${reference.description || files[0]!.name}：缺少物理空间坐标，按单张影像查看`)
      } catch (error) { warnings.push(`${headers[0]?.description || files[0]?.name}：${(error as Error).message}`) }
    }
    if (unreadable > 30) warnings.push(`另有 ${unreadable - 30} 个文件无法读取`)
    self.postMessage({ result: { sources, warnings, workspace }, cacheRecords, inputRecords })
  } catch (error) { self.postMessage({ error: (error as Error).message }) }
}
