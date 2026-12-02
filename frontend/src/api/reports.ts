import { request } from './client'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
export const reportFields = [['facility','医疗机构'],['department','科室'],['record_number','病历号'],['examination_item','检查项目'],['clinical_info','临床资料'],['technique','检查方法'],['findings','影像所见'],['impression','诊断意见'],['recommendations','建议']] as const
export type ReportCase = 'unselected' | 'malignant_without_biopsy' | 'benign_without_biopsy' | 'biopsy_recommended'
export type AnalysisEvidence = {alignment_job_id:number|null;hotspot_revision:string|null;prediction_job_id:number|null}
export type ReportContent = Record<typeof reportFields[number][0], string> & { format?:'simple-v1'|'legacy'; ai_demo?: boolean; case_type?:ReportCase;decision_basis?:string;patient_summary?:string;follow_up?:string;hotspot_revision?:string;analysis_evidence?:AnalysisEvidence|null;analysis_snapshot_token?:string }
export interface ReportTarget { id:string;slice:number;mri_index:number[];target_lps_mm:number[];pet_lps_mm:number[];peak_value:number;volume_mm3:number;included:boolean }
export interface AiDraft { targets_status?:string;prediction_at?:string|null; mode: 'patient_results'; source: string; notice: string; snapshot_token?:string;display_mode?:'heatmap'|'candidates'; heatmap?:{revision?:string;range:[number,number];default_slice:number;empty_signal:boolean;size?:number[]|null};targets?:ReportTarget[]; lesion_count: number; coordinate_system: string; probability_percent:number|null;recommended_case:ReportCase;recommendation_basis:string;evidence:{alignment_job_id:number|null;hotspot_revision:string|null;prediction_job_id:number|null};lesions: { slice?:number; id: string; location: string; suspicion: string;suspicion_label:string;volume_mm3:number;peak_value:number; target_lps_mm: number[] }[]; suggestions: Partial<ReportContent> }

type Actor = { id: number; name: string; at: string }
export interface ClinicalReport {
  created_at?: string | null
  auto_filled?: boolean
  evidence_stale?:boolean
  recommendation?:AiDraft
  id: number | null; status: string; revision: number; risk_level: string; archived: boolean
  document: ReportContent & { author?: Actor; reviewer?: Actor; finalized?: Actor; ai_result?: AiDraft }
  operator?: { id: number; name: string; department: string }
  patient: { psa?: number|null; ft_psa?:number|string|null; name: string; sex: string; age: number|null; patient_number: string; exam_number: string; exam_date: string }
  history: { revision: number; action: string; actor: Actor; reason: string; before: unknown; after: { document: Partial<ReportContent>; status: string; risk_level: string } }[]
}
export type ReportAction = 'save' | 'finalize' | 'submit' | 'approve' | 'return' | 'amend'
export const reportsApi = {
  aiDraft: (eid: number) => request<AiDraft>(`/examinations/${eid}/clinical-report/ai-draft`),
  get: (eid: number) => request<ClinicalReport>(`/examinations/${eid}/clinical-report`),
  update: async (eid: number, value: { revision: number; action: ReportAction; document?: ReportContent; risk_level?: string; reason?: string }) => {
    const report = await request<ClinicalReport>(`/examinations/${eid}/clinical-report`, { method: 'POST', body: JSON.stringify(value) })
    notifyStatisticsUpdated()
    return report
  },
}
