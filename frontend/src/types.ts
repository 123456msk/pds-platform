export type Role = 'doctor' | 'admin'
export interface User {
  id: number
  username: string
  display_name: string
  department: string
  facility: string
  roles: Role[]
  active: boolean
  must_change_password: boolean
  last_login_at: string | null
  login_locked_until?: string | null
  login_retry_after?: number
  failed_login_attempts?: number
}
export interface Identity {
  user: User
  csrf_token: string
  expires_at: string
  idle_minutes: number
}
export interface PlatformConfig { demo: boolean; idle_minutes: number }
export type Sex = 'male' | 'female' | 'unknown'
export interface PatientRecord {
  id: number
  patient_number: string
  name: string
  sex: Sex
  age: number | null
  phone: string
  notes: string
  exam_count: number
  last_exam_date: string | null
  created_at: string
  updated_at: string
  revision: string
}
export interface PatientInput {
  name: string
  patient_number?: string | null
  sex?: Sex
  age?: number | null
  phone?: string
  notes?: string
}
export type PatientUpdate = Pick<PatientRecord, 'name' | 'sex' | 'age' | 'phone' | 'notes'> & { expected_revision: string }
export interface DeletionPreview {
  revision: string
  examination_ids: number[]
  counts: { examinations: number; studies: number; series: number; files: number; imports: number; analyses: number; reports: number }
  active_imports: number
  active_analyses: number
  blocked: boolean
}
export interface DeletionResult { ok: boolean; disk_cleaned: boolean; counts: DeletionPreview['counts'] }
export interface ExaminationRecord {
  id: number
  exam_number: string
  patient_id: number
  exam_date: string
  modalities: string[]
  doctor: string
  notes: string
  status: string
  created_at: string
}
export interface ExaminationInput { exam_date: string; modalities: string[]; notes: string }
export type ExaminationStatus = 'pending_import' | 'pending_review' | 'confirmed'
export interface Page<T> { items: T[]; total: number }
export interface DoctorInput { username: string; display_name: string; department: string; facility?: string; temporary_password: string }
export interface DoctorImportRow { row_number: number; username: string; display_name: string; department: string; valid: boolean; errors: string[]; created?: boolean }
export interface DoctorImportPreview { rows: DoctorImportRow[]; total: number; valid_count: number; invalid_count: number }
export interface DoctorImportResult { created_count: number; failed_count: number; rows: DoctorImportRow[] }

// 存储卷管理
export interface StorageVolume {
  id: string
  root: string
  label: string
  disk_free_bytes: number | null
}

// 影像相关
export type Modality = 'MRI' | 'CT' | 'PET'
export type SeriesType = 'T2WI' | 'DWI' | 'ADC' | 'CT' | 'PET' | 'MRI' | 'other'
export interface ImagingSummaryTypeInfo {
  series_type: SeriesType
  series_count: number
  count: number
  ready: boolean
  description: string
  width: number
  height: number
  file_format: string
  modality: string
}
export interface ImagingSummary {
  MRI: { count: number; ready: boolean; series_count: number }
  CT: { count: number; ready: boolean; series_count: number }
  PET: { count: number; ready: boolean; series_count: number }
  types: Record<string, ImagingSummaryTypeInfo>
}
export interface ImagingSeriesRecord {
  id: number
  study_id: number
  series_uid: string
  modality: string
  series_type: SeriesType
  series_description: string
  protocol_name: string
  file_format: string
  slice_count: number
  width: number
  height: number
  pixel_spacing: string
  slice_thickness: string
  parse_status: string
  original_path: string
  nifti_path: string
  model_input_url?: string
  standard_shape?: number[]
  conversion_status: string
  conversion_error: string
  model_input_metadata?: {
    intensity?: { space: 'unknown' | 'mr_signal' | 'ct_hu' | 'ct_raw' | 'pet_raw' | 'pet_scaled' | 'pet_bqml' | 'pet_suvbw'; slope?: number; intercept?: number }
    shape?: number[]
    fourth_dimension?: string
    volumes?: { index: number; b_value_s_per_mm2: number; slice_count: number }[]
  }
  review_status: string
  auto_classified: boolean
  error: string
  created_at: string
}
export interface ImagingFileRecord { id: number; filename: string; file_size: number; instance_number: number; file_format: string }
export interface ImportJobRecord { id: number; job_no: string; modality: string; status: string; progress: number; total_files: number; parsed_files: number; error: string; created_at: string; finished_at: string | null }
export interface UploadResult { job_id: number; job_no: string; status: string; series: ImagingSeriesRecord[] }
