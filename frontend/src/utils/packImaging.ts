import type { Modality } from '../types'
import type { ImagingArchiveLimits, LocalImagingInfo } from './localImaging'

function pack(files: File[], modality: Modality, limits: ImagingArchiveLimits, progress: (count: number, total: number) => void) {
  return new Promise<{ archive?: File; uploads: File[]; local: LocalImagingInfo }>((resolve, reject) => {
    const worker = new Worker(new URL('./imagingZip.worker.ts', import.meta.url), { type: 'module' })
    worker.onmessage = (event: MessageEvent<{ count?: number; total?: number; blob?: Blob; uploads?: File[]; local?: LocalImagingInfo; error?: string }>) => {
      if (event.data.error) { worker.terminate(); reject(new Error(event.data.error)) }
      else if (event.data.local) {
        worker.terminate()
        resolve({ uploads: event.data.uploads || [], archive: event.data.blob ? new File([event.data.blob], 'dicom_upload.zip', { type: 'application/zip' }) : undefined, local: event.data.local })
      } else if (event.data.count !== undefined) progress(event.data.count, event.data.total || 0)
    }
    worker.onerror = () => { worker.terminate(); reject(new Error('本地 DICOM 打包失败，请检查所选文件')) }
    worker.postMessage({ files, modality, limits })
  })
}

export async function packImaging(files: File[], modality: Modality, limits: ImagingArchiveLimits, progress: (count: number, total: number) => void) {
  const result = await pack(files, modality, limits, progress)
  const uploads = result.uploads
  if (result.archive) uploads.push(result.archive)
  return { uploads, local: result.local }
}
