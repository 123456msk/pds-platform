import { request } from './client'

export interface TransferRow { index: number; patient_number: string; name: string; examinations: number; files: number; error: string; notice?: string }
export interface TransferResult { index: number; patient_number: string; status: 'succeeded' | 'failed'; patient_id?: number; error: string }
export interface CaseTransferTask { id: string; kind: 'import' | 'export'; status: 'uploading' | 'validating' | 'preview' | 'queued' | 'running' | 'completed' | 'failed'; progress: number; message: string; rows: TransferRow[]; results: TransferResult[]; error: string }

export const caseTransferApi = {
  preview(archive?: File, manifest?: File) {
    const form = new FormData()
    if (archive) form.append('archive', archive)
    if (manifest) form.append('manifest', manifest)
    return request<CaseTransferTask>('/case-transfers/preview', { method: 'POST', body: form }, 3600000)
  },
  export(patientIds: number[], includeFiles: boolean) {
    return request<CaseTransferTask>('/case-transfers/export', { method: 'POST', body: JSON.stringify({ patient_ids: patientIds, include_files: includeFiles }) })
  },
  status(id: string) { return request<CaseTransferTask>(`/case-transfers/${id}`) },
  start(id: string, indices: number[]) { return request<CaseTransferTask>(`/case-transfers/${id}/start`, { method: 'POST', body: JSON.stringify({ indices }) }) },
  retry(id: string) { return request<CaseTransferTask>(`/case-transfers/${id}/retry`, { method: 'POST' }) },
  discard(id: string) { return request(`/case-transfers/${id}`, { method: 'DELETE' }) },
}
