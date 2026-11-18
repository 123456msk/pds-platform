import { request } from './client'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'

export interface Statistics {
  counts: { total_patients: number; total_examinations: number; completed: number; pending: number; running: number; failed: number; confirmed_reports: number; sample_reports: number; detection_positive: number; detection_negative: number; detection_unknown: number; detection_sample: number }
  risk_distribution: Record<'low' | 'medium' | 'high' | 'unknown', number>
  high_risk_percent: number | null
  detection_percent: number | null
  risk_denominator: number
  detection_denominator: number
  trend: { date: string; examinations: number; completed: number }[]
  generated_at: string
  filters: { start: string | null; end: string | null; date_basis: string }
}
export interface DetectionOutcome { outcome: 'positive' | 'negative' | 'unknown'; note: string; updated_at: string | null; version: string; prediction_job_id: number | null; report_id: number | null; report_revision: number; workflow_revision: number; editable: boolean; stale: boolean; blocked_reason: string }
export const statisticsApi = {
  get(start?: string, end?: string) {
    const query = new URLSearchParams()
    if (start) query.set('start', start)
    if (end) query.set('end', end)
    return request<Statistics>(`/statistics${query.size ? `?${query}` : ''}`, {}, 60000)
  },
  outcome: (eid: number) => request<DetectionOutcome>(`/examinations/${eid}/detection`),
  saveOutcome: async (eid: number, value: DetectionOutcome) => {
    const result = await request<DetectionOutcome>(`/examinations/${eid}/detection`, { method: 'POST', body: JSON.stringify({ outcome: value.outcome, note: value.note, expected_version: value.version, prediction_job_id: value.prediction_job_id, report_id: value.report_id, report_revision: value.report_revision, workflow_revision: value.workflow_revision }) })
    notifyStatisticsUpdated()
    return result
  },
}
