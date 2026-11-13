import { request } from './client'
import { reconcileReadingSources } from '../utils/reading/sourceRevision'

export type ReadingKind = 't2w' | 'ct' | 'pet' | 'dwi' | 'adc' | 'other'
export type ReadingStage = 'original' | 'segmentation' | 'alignment' | 'prediction'
export interface ReadingSliceProvenance {
  axis: 0 | 1 | 2
  volumes: {
    instance_numbers: (string | number | null)[]
    frame_numbers?: (number | null)[]
  }[]
}
export interface ReadingHeadToFoot {
  axis: 0 | 1 | 2
  reverse: boolean
  count: number
  index_base: 1
  coordinate: 'patient_z_mm'
  order: 'descending'
  reference: 'slice_center'
  first_center_z_mm: number
  last_center_z_mm: number
  step_z_mm: number
}
export interface ReadingGeometry {
  contract_version?: string
  canonical_orientation?: string
  grid_id: string
  affine_lps: number[][]
  shape: number[]
  spacing_mm: number[]
  origin_lps: number[]
  direction_lps: number[]
  spatial_verified: boolean
  reference_id?: string
  to_reference_lps?: number[][]
  frame_of_reference_uid?: string
  head_to_foot?: ReadingHeadToFoot
  anatomical_axes?: Record<'axial' | 'coronal' | 'sagittal', { axis: 0 | 1 | 2; reverse: boolean; count: number }>
}
export interface ReadingImage {
  url: string
  content_id?: string
  file?: File
  dicomFiles?: File[]
  name: string
  shape: number[]
  spacing: number[]
  volume_count: number
  byte_size: number
  decoded_byte_size?: number
  geometry?: ReadingGeometry
  slice_provenance?: ReadingSliceProvenance | null
}
export interface ReadingMask extends ReadingImage {
  zone: string
  id?: string
  color?: string
  label: string
}
export interface ReadingSource {
  id: string
  label: string
  kind: ReadingKind
  stage: ReadingStage
  series_id: number
  examination_id?: number
  job_id?: number
  job_no?: string
  review_status: string
  is_current: boolean
  editable: boolean
  image: ReadingImage
  masks: ReadingMask[]
}
export interface ReadingCatalog {
  examination_id: number
  patient_id: number
  patient_name: string
  exam_number: string
  sources: ReadingSource[]
  warnings: string[]
}
export interface VoxelChange { index: number; label: number }
function revisionBase(source: ReadingSource) {
  const grid = source.image.geometry?.grid_id, content = source.image.content_id
  if (!grid || !content) throw new Error('影像版本信息不完整，请刷新影像后再保存修改')
  return { base_grid_id: grid, base_image_content_id: content }
}
export const readingApi = {
  catalog: (id: number, jobId?: number, seriesIds?: number[], kinds?: string[]) => {
    const query = new URLSearchParams()
    if (jobId) query.set('job_id', String(jobId))
    if (seriesIds?.length) query.set('series_ids', seriesIds.join(','))
    if (kinds?.length) query.set('kinds', kinds.join(','))
    return request<ReadingCatalog>(`/examinations/${id}/reading${query.size ? `?${query}` : ''}`, {}, 120000).then((catalog): ReadingCatalog => {
      const sources = catalog.sources.map(source => ({ ...source, examination_id: source.examination_id ?? id,
        masks: source.masks.map(mask => ({ ...mask, id: mask.id || mask.zone })) }))
      reconcileReadingSources(sources)
      return { ...catalog, sources }
    })
  },
  save: (id: number, source: ReadingSource, changes: VoxelChange[]) =>
    request<{ job_id: number; source_id: string }>(`/examinations/${id}/reading/revisions`, {
      method: 'POST',
      body: JSON.stringify({ job_id: source.job_id, kind: source.kind, base_source_id: source.id, ...revisionBase(source), changes }),
    }, 120000),
  saveFiles: (id: number, source: ReadingSource, masks: { zone: string; file: File }[]) => {
    const base = revisionBase(source)
    const body = new FormData()
    body.set('job_id', String(source.job_id)); body.set('kind', source.kind); body.set('base_source_id', source.id)
    body.set('base_grid_id', base.base_grid_id); body.set('base_image_content_id', base.base_image_content_id)
    for (const mask of masks) body.append('mask_files', mask.file, `${mask.zone}.nii`)
    return request<{job_id:number;source_id:string;validation_issues?:{kind:string;issues:string[]}[]}>(`/examinations/${id}/reading/revisions/files`, {method:'POST',body}, 600000)
  },
}
