import type { Workflow } from './workflow'
import { registerRecordResponse } from '../utils/recordEditing'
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
  streamable?: boolean
  url: string
  content_id?: string
  file?: File
  dicomFiles?: File[]
  name: string
  shape: number[]
  spacing: number[]
  volume_count: number
  /** DWI b-value in s/mm² for each native volume index; null means unknown. */
  diffusion_b_values?: (number | null)[]
  byte_size: number
  decoded_byte_size?: number
  intensity?: { space?: string; slope?: number; intercept?: number }
  geometry?: ReadingGeometry
  slice_provenance?: ReadingSliceProvenance | null
}
export interface ReadingMask extends ReadingImage {
  zone: string
  id?: string
  color?: string
  label: string
}
export interface ProstateSliceRange {
  axis: 0 | 1 | 2
  count: number
  /** Sum of foreground voxels across prostate masks at each native slice. */
  occupied_counts?: number[]
  /** Inclusive native voxel indices. */
  range: { start: number; end: number } | null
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
  mask_revision?: string
  review_status: string
  is_current: boolean
  editable: boolean
  can_remap_mri?: boolean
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
  mask_patch_limit?: number
}
export interface VoxelChange { index: number; label: number }
export type MaskZone = 'wg' | 'pz' | 'tz'
export type MaskVoxelPatch = Partial<Record<MaskZone, VoxelChange[]>>
function revisionBase(source: ReadingSource) {
  const grid = source.image.geometry?.grid_id, content = source.image.content_id
  if (!grid || !content) throw new Error('影像版本信息不完整，请刷新影像后再保存修改')
  return { base_grid_id: grid, base_image_content_id: content, base_mask_revision: source.mask_revision ?? '' }
}
export interface MaskSaveResult {
  job_id: number
  mask_revision?: string
  source_id: string
  review_status: string
  is_current: boolean
  can_confirm: boolean
  validation_issues: { kind: string; issues: string[] }[]
  workflow: Workflow
}
export interface MriRemapResult extends Omit<MaskSaveResult, 'can_confirm' | 'mask_revision'> {
  mask_revision: string
  mapped_modalities: ReadingKind[]
  skipped_modalities?: { kind: ReadingKind; reason: string }[]
}
function acceptSavedRevision<T extends { workflow: Workflow }>(id: number, result: T) {
  registerRecordResponse(`/examinations/${id}/workflow`, result.workflow)
  window.dispatchEvent(new CustomEvent('pds:workflow-updated', { detail: { examinationId: id, workflow: result.workflow } }))
  return result
}
export const readingApi = {
  prostateRange: (id: number, jobId: number, kind: ReadingKind, maskRevision: string) => {
    const query = new URLSearchParams({ mask_revision: maskRevision })
    return request<ProstateSliceRange | null>(`/examinations/${id}/reading/jobs/${jobId}/${kind}/prostate-range?${query}`, {}, 120000)
  },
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
    request<MaskSaveResult>(`/examinations/${id}/reading/revisions`, {
      method: 'POST',
      body: JSON.stringify({ job_id: source.job_id, kind: source.kind, base_source_id: source.id, ...revisionBase(source), changes }),
    }, 120000).then(result => acceptSavedRevision(id, result)),
  savePatch: (id: number, source: ReadingSource, masks: MaskVoxelPatch) =>
    request<MaskSaveResult>(`/examinations/${id}/reading/revisions/patch`, {
      method: 'POST',
      body: JSON.stringify({ job_id: source.job_id, kind: source.kind, base_source_id: source.id, ...revisionBase(source), masks }),
    }, 120000).then(result => acceptSavedRevision(id, result)),
  remapMri: (id: number, jobId: number, maskRevision: string) =>
    request<MriRemapResult>(`/examinations/${id}/reading/jobs/${jobId}/remap-mri`, {
      method: 'POST',
      body: JSON.stringify({ mask_revision: maskRevision }),
    }, 120000).then(result => acceptSavedRevision(id, result)),
  saveFiles: async (id: number, source: ReadingSource, masks: { zone: string; file: File }[], displayCounts?: number[]) => {
    const base = revisionBase(source)
    const body = new FormData()
    body.set('job_id', String(source.job_id)); body.set('kind', source.kind); body.set('base_source_id', source.id)
    body.set('base_grid_id', base.base_grid_id); body.set('base_image_content_id', base.base_image_content_id)
    body.set('base_mask_revision', base.base_mask_revision || 'initial')
    if (displayCounts) body.set('display_counts', JSON.stringify(displayCounts))
    for (const { zone, file } of masks) {
      if (file.name.endsWith('.nii.gz')) {
        body.append('mask_files', file, `${zone}.nii.gz`)
        continue
      }
      if (file.size >= 1024 * 1024 && typeof CompressionStream !== 'undefined') {
        const compressed = await new Response(file.stream().pipeThrough(new CompressionStream('gzip'))).blob()
        if (compressed.size < file.size) {
          body.append('mask_files', compressed, `${zone}.nii.gz`)
          continue
        }
      }
      body.append('mask_files', file, `${zone}.nii`)
    }
    return request<MaskSaveResult>(`/examinations/${id}/reading/revisions/files`, {method:'POST',body}, 600000).then(result => acceptSavedRevision(id, result))
  },
}
