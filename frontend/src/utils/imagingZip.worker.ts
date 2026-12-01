import { createDicomZip } from './imagingZip'
import { filterImagingFiles, type ImagingArchiveLimits } from './localImaging'
import type { Modality } from '../types'

self.onmessage = async (event: MessageEvent<{ files: File[]; modality: Modality; limits: ImagingArchiveLimits }>) => {
  try {
    const { files, modality, limits } = event.data
    const filtered = await filterImagingFiles(files, modality, limits)
    if (!filtered.files.length && !filtered.archives.length) throw new Error(`未找到可导入的 ${modality === 'MRI' ? 'MRI' : 'PSMA PET/CT'} 影像，其他模态及无效文件已过滤`)
    const dicom = filtered.files.filter(file => !/\.nii(\.gz)?$/i.test(file.name))
    const uploads = [...filtered.archives, ...filtered.files.filter(file => /\.nii(\.gz)?$/i.test(file.name))]
    const blob = dicom.length ? await createDicomZip(dicom, count => self.postMessage({ count, total: dicom.length })) : undefined
    self.postMessage({ blob, uploads, local: filtered.local })
  } catch (error) { self.postMessage({ error: (error as Error).message }) }
}
