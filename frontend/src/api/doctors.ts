import { request } from './client'
import type { DoctorImportPreview, DoctorImportResult, DoctorInput, Page, User } from '../types'
import type { DoctorCsvBatch } from '../utils/doctorCsv'

export const doctorsApi = {
  list(q: string, page: number) { return request<Page<User>>(`/admin/doctors?${new URLSearchParams({q, page: String(page)})}`) },
  create(data: DoctorInput) { return request<User>('/admin/doctors', {method:'POST',body: JSON.stringify(data)}) },
  setStatus(id: number, active: boolean) { return request<User>(`/admin/doctors/${id}/status`, {method:'PATCH', body: JSON.stringify({active})}) },
  resetPassword(id: number, temporary_password: string) { return request<User>(`/admin/doctors/${id}/reset-password`, {method:'POST', body: JSON.stringify({temporary_password})}) },
  unlock(id: number) { return request<{ok:boolean}>(`/admin/doctors/${id}/unlock`, {method:'POST'}) },
  remove(id: number) { return request<{ok:boolean}>(`/admin/doctors/${id}`, {method:'DELETE'}) },
  preview(content: string) { return request<DoctorImportPreview>('/admin/doctors/import/preview', {method:'POST',body: JSON.stringify({content})}, 60000) },
  import(batch: DoctorCsvBatch) { return request<DoctorImportResult>('/admin/doctors/import', {method:'POST',body: JSON.stringify({content:batch.content,line_offset:batch.line_offset})}, 120000) },
}
