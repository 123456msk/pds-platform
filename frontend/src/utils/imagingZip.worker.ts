import { createDicomZip } from './imagingZip'
import { readLocalImaging } from './localImaging'
import type { Modality } from '../types'

self.onmessage = async (event: MessageEvent<{ files: File[]; modality: Modality; maxEntries: number }>) => {
  try {
    const { files, modality, maxEntries } = event.data
    const dicom = files.filter(file => !/\.(zip|nii|nii\.gz)$/i.test(file.name))
    const local = await readLocalImaging(files, modality, maxEntries)
    const blob = dicom.length ? await createDicomZip(dicom, count => self.postMessage({ count, total: dicom.length })) : undefined
    self.postMessage({ blob, local })
  } catch (error) { self.postMessage({ error: (error as Error).message }) }
}
