import type { Modality } from '../types'
import type { LocalImagingInfo } from './localImaging'

function pack(files: File[], modality: Modality, maxEntries: number, progress: (count: number, total: number) => void) {
  return new Promise<{ archive?: File; local: LocalImagingInfo }>((resolve, reject) => {
    const worker = new Worker(new URL('./imagingZip.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = (event: MessageEvent<{ count?: number; total?: number; blob?: Blob; local?: LocalImagingInfo; error?: string }>) => {
      if (event.data.error) { worker.terminate(); reject(new Error(event.data.error)) }
      else if (event.data.local) {
        worker.terminate()
        resolve({ archive: event.data.blob ? new File([event.data.blob], 'dicom_upload.zip', { type: 'application/zip' }) : undefined, local: event.data.local })
      } else if (event.data.count !== undefined) progress(event.data.count, event.data.total || 0)
    }
    worker.onerror = () => { worker.terminate(); reject(new Error('本地 DICOM 打包失败，请检查所选文件')) }
    worker.postMessage({ files, modality, maxEntries })
  })
}

export async function packImaging(files: File[], modality: Modality, maxEntries: number, progress: (count: number, total: number) => void) {
  const passthrough: File[] = []
  for (const file of files) {
    if (/\.(zip|nii|nii\.gz)$/i.test(file.name)) passthrough.push(file)
  }
  const result = await pack(files, modality, maxEntries, progress)
  if (result.archive) passthrough.push(result.archive)
  return { uploads: passthrough, local: result.local }
}
