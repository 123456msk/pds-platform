import { request } from './client'
import type { ImagingFileRecord, ImagingSeriesRecord, ImagingSummary, ImportJobRecord, Modality, UploadResult } from '../types'
import { packImaging } from '../utils/packImaging'

export const imagingApi = {
  summary(examinationId: number) { return request<ImagingSummary>(`/examinations/${examinationId}/imaging/summary`) },
  series(examinationId: number) { return request<{ items: ImagingSeriesRecord[] }>(`/examinations/${examinationId}/imaging/series`) },
  async prepareUpload(files: File[], progress: (count: number, total: number) => void = () => {}, modality: Modality = 'MRI') {
    const limits = await request<{ max_upload_bytes: number; max_archive_members: number;
      max_archive_uncompressed_bytes?: number; max_archive_compression_ratio?: number }>('/examinations/imaging/limits')
    if (files.length > limits.max_archive_members) throw new Error(`文件数量超过上限（${limits.max_archive_members} 个）`)
    const checkSize = (items: File[]) => {
      if (items.reduce((sum, file) => sum + file.size, 0) > limits.max_upload_bytes) throw new Error(`上传总大小超过上限（${limits.max_upload_bytes / 1024 ** 3} GiB）`)
    }
    checkSize(files)
    const prepared = await packImaging(files, modality, {
      maxEntries: limits.max_archive_members,
      maxUncompressedBytes: limits.max_archive_uncompressed_bytes,
      maxCompressionRatio: limits.max_archive_compression_ratio,
    }, progress)
    checkSize(prepared.uploads)
    return prepared
  },
  uploadPrepared(examinationId: number, modality: Modality, uploads: File[]) {
    const form = new FormData()
    for (const file of uploads) form.append('files', file)
    // 大文件夹上传允许等待 60 分钟，解析仍由后台任务执行。
    return request<UploadResult>(`/examinations/${examinationId}/imaging/upload?modality=${modality}`, { method: 'POST', body: form }, 3600000)
  },
  classify(examinationId: number, seriesId: number, data: { series_type?: string; modality?: string }) {
    return request<ImagingSeriesRecord>(`/examinations/${examinationId}/imaging/series/${seriesId}`, { method: 'PATCH', body: JSON.stringify(data) })
  },
  confirm(examinationId: number, seriesId: number) {
    return request<ImagingSeriesRecord>(`/examinations/${examinationId}/imaging/series/${seriesId}/confirm`, { method: 'POST' })
  },
  files(examinationId: number, seriesId: number) { return request<{ items: ImagingFileRecord[] }>(`/examinations/${examinationId}/imaging/series/${seriesId}/files`) },
  intensity(examinationId: number, seriesId: number, data: { space: string; slope: number; intercept: number }) {
    return request<ImagingSeriesRecord>(`/examinations/${examinationId}/imaging/series/${seriesId}/intensity`, { method: 'PATCH', body: JSON.stringify(data) })
  },
  previewUrl(examinationId: number, seriesId: number, index: number) { return `/api/examinations/${examinationId}/imaging/series/${seriesId}/preview?index=${index}` },
  remove(examinationId: number, seriesId: number) { return request<{ ok: boolean }>(`/examinations/${examinationId}/imaging/series/${seriesId}`, { method: 'DELETE' }) },
  removeByModality(examinationId: number, modality: Modality, seriesType?: string) {
    const qs = new URLSearchParams({ modality, ...(seriesType ? { series_type: seriesType } : {}) })
    return request<{ ok: boolean; removed: number }>(`/examinations/${examinationId}/imaging/by-modality?${qs}`, { method: 'DELETE' })
  },
  clearAll(examinationId: number) { return request<{ ok: boolean; removed: number }>(`/examinations/${examinationId}/imaging/all`, { method: 'DELETE' }) },
  jobs(examinationId: number) { return request<{ items: ImportJobRecord[] }>(`/examinations/${examinationId}/imaging/jobs`) },
}
