import { request } from './client'
import type { DeletionPreview, DeletionResult, ExaminationInput, ExaminationRecord, Page, PatientInput, PatientRecord, PatientUpdate } from '../types'
import { withPatientDeletionPermission } from '../utils/recordEditing'

export const patientsApi = {
  list(q: string, page: number) { return request<Page<PatientRecord>>(`/patients?${new URLSearchParams({q, page: String(page)})}`) },
  create(data: PatientInput) { return request<PatientRecord>('/patients', {method:'POST', body: JSON.stringify(data)}) },
  detail(id: number) { return request<PatientRecord>(`/patients/${id}`) },
  update(id: number, data: PatientUpdate) { return request<PatientRecord>(`/patients/${id}`, {method:'PATCH', body: JSON.stringify(data)}) },
  deletionPreview(id: number) { return request<DeletionPreview>(`/patients/${id}/deletion-preview`) },
  remove(id: number, preview: DeletionPreview) { return withPatientDeletionPermission(preview.examination_ids, signal => request<DeletionResult>(`/patients/${id}`, {method:'DELETE', signal, body: JSON.stringify({expected_revision:preview.revision})}, 120000)) },
  examinations(id: number, page: number) { return request<Page<ExaminationRecord>>(`/patients/${id}/examinations?page=${page}`) },
  examination(patientId: number, examinationId: number) { return request<ExaminationRecord>(`/patients/${patientId}/examinations/${examinationId}`) },
  createExamination(id: number, data: ExaminationInput) { return request<ExaminationRecord>(`/patients/${id}/examinations`, {method:'POST', body: JSON.stringify(data)}) },
  examinationDeletionPreview(patientId: number, examinationId: number) { return request<DeletionPreview>(`/patients/${patientId}/examinations/${examinationId}/deletion-preview`) },
  deleteExamination(patientId: number, examinationId: number, expectedRevision: string) { return request<DeletionResult>(`/patients/${patientId}/examinations/${examinationId}`, {method:'DELETE', body:JSON.stringify({expected_revision:expectedRevision})}, 120000) },
}
