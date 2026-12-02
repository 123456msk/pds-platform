import { ApiError, apiSessionGeneration, request } from './client'
import type { ReadingGeometry } from './reading'
import type { Modality, Sex } from '../types'
import type { NativeAnalysisRange } from '../utils/analysisRanges'
export interface ModelOption {id:string;name:string;description:string;version:string;ready:boolean;problems:string[]}
export interface ModelStage {id:string;name:string;default_id:string;options:ModelOption[]}
export interface ExecutionInfo {device?:string;device_name?:string;measured_at?:number;queue_seconds?:number;elapsed_seconds?:number;stage_seconds?:number;progress_kind?:string;stages?:{stage:string;seconds:number}[]}
interface SegmentationLocalization {
  centroid_lps_mm?: [number, number, number] | null
  head_to_foot_range?: NativeAnalysisRange['head_to_foot_range']
}
export interface MappedMaskRange { start: number; end: number }
export interface AnalysisJob {execution?:ExecutionInfo;started_at?:string;is_current?:boolean;stale_reason?:string;phase?:string;spatial_contract?:string;spatial_compatible?:boolean;created_at?:string;finished_at?:string;ranges?:{mri_range?:NativeAnalysisRange;ct_range?:NativeAnalysisRange};id:number;job_no:string;status:string;stage:string;progress:number;error:string;provider_snapshot:Record<string,{id:string;version:string}>;result:{revision?:{id?:string};edited_at?:string;analysis_run_id?:number;edited_from_job_id?:number;phase?:string;review_status?:string;mri_localization?:SegmentationLocalization;ct_localization?:SegmentationLocalization;mapped_mask_ranges?:Partial<Record<'ct'|'pet'|'dwi'|'adc',MappedMaskRange>>;pet_alignment_status?:'aligned'|'reference_unverified'|'mask_outside_fov';pet_alignment_reason?:string;prediction?:{probability_percent:number};artifacts?:{id:string;filename:string}[]}}
export interface AnalysisClinical { age: number | null; psa: number | null; ft_psa: number | string | null }
export interface OneClickRun {
  id: string
  status: 'queued' | 'running' | 'succeeded' | 'failed'
  phase: 'segmentation' | 'alignment' | 'prediction' | 'hotspots' | 'targets' | 'report'
  error?: string
  report_id?: number
}
export function isOneClickActive(run?: OneClickRun | null) {
  return run?.status === 'queued' || run?.status === 'running'
}
export interface Workflow {one_click?:OneClickRun|null;one_click_blocker?:string;report_reset_revision?:number;stage_states?:Record<string,{status:string;reason:string;job_id?:number;previous_job_id?:number}>;exam_number:string;exam_date:string;exam_modalities:string[];patient_sex:Sex;patient_name:string;patient_id:number;status_label:string;archived:boolean;images_reviewed:boolean;analysis_enabled:boolean;images_pending:number;active_imports:number;problems:string[];selected_series:Record<string,number|null>;clinical:Partial<AnalysisClinical>;series:{id:number;modality:Modality;series_type:string;description:string;shape:number[];geometry?:ReadingGeometry;can_analyze:boolean}[];model_stages:ModelStage[];stages:Record<string,AnalysisJob>;jobs:AnalysisJob[];report:{id:number;status:string;summary:string;risk_level:string;revision?:number;evidence_stale?:boolean}|null;cards:{key:string;title:string;status:string;enabled:boolean}[]}
export interface AnalysisDeletionPlan {resets_report:boolean;already_deleted:boolean;job_id:number;job_ids?:number[];analysis_count?:number;revision:string;jobs:{id:number;job_no:string;phase:string;status:string;is_selected:boolean}[];reports:{id:number;status:string}[];blocked:boolean;reasons:string[];cleanup_pending:boolean}
export function canEnterAnalysis(workflow: Workflow | undefined, importing = false) {
 return !importing && workflow?.images_reviewed === true && workflow.analysis_enabled === true
}
type WorkflowEntry = { value?: Workflow; updated: number; pending?: Promise<Workflow> }
const workflows = new Map<number, WorkflowEntry>()
let workflowSession = -1
function sessionWorkflows() {
  const current = apiSessionGeneration()
  if (current !== workflowSession) { workflows.clear(); workflowSession = current }
  return workflows
}
function cachedWorkflow(id: number) {
  const entry = sessionWorkflows().get(id)
  return entry?.value && Date.now() - entry.updated < 30000 ? structuredClone(entry.value) : undefined
}
async function loadWorkflow(id: number, force = false): Promise<Workflow> {
  const entries = sessionWorkflows()
  const requestedSession = workflowSession
  let entry = entries.get(id)
  if (!entry) { entry = { updated: 0 }; entries.set(id, entry) }
  if (force || !entry.pending) {
    const session = workflowSession
    const requestEntry = entry
    const pending = request<Workflow>(`/examinations/${id}/workflow`).then(value => {
      if (apiSessionGeneration() === session && requestEntry.pending === pending) {
        requestEntry.value = structuredClone(value)
        requestEntry.updated = Date.now()
      }
      return value
    }).finally(() => { if (requestEntry.pending === pending) requestEntry.pending = undefined })
    entry.pending = pending
    while (entries.size > 24) entries.delete(entries.keys().next().value!)
  }
  const value = await entry.pending!
  if (requestedSession !== apiSessionGeneration()) throw new ApiError(401, '登录状态已变化，请重新加载页面')
  return structuredClone(value)
}

export const workflowApi={
 status:(id:number)=>request<{jobs:Pick<AnalysisJob,'id'|'status'|'stage'|'progress'|'error'|'execution'>[]}>(`/examinations/${id}/analysis/status`),
 get:loadWorkflow,
 peek:cachedWorkflow,
 confirmSeries(id: number, scope?: { modality: Modality; seriesType: string }) {
   const query = scope ? `?${new URLSearchParams({ modality: scope.modality, series_type: scope.seriesType })}` : ''
   return request<{ confirmed: number; already_confirmed: number; skipped: number; items: { series_id: number; reason: string }[] }>(
     `/examinations/${id}/workflow/confirm-series${query}`, { method: 'POST' }, 120000)
 },
 saveClinical:(id:number,clinical:Partial<AnalysisClinical>)=>request<Workflow>(`/examinations/${id}/workflow/clinical`,{method:'PUT',body:JSON.stringify(clinical)}),
 action:<T=Workflow>(id:number,path:string,data?:unknown,method='POST')=>request<T>(`/examinations/${id}/${path}`,{method,body:data===undefined?undefined:JSON.stringify(data)},120000),
 cancel:(id:number)=>request(`/analysis-jobs/${id}/cancel`,{method:'POST'}),
 deletionPlan:(id:number)=>request<AnalysisDeletionPlan>(`/analysis-jobs/${id}/deletion`),
 delete:(id:number,revision:string)=>request<{deleted:boolean;job_ids:number[];cleanup_pending:number[]}>(`/analysis-jobs/${id}`,{method:'DELETE',body:JSON.stringify({revision})},120000),
 batchDeletionPlan:(eid:number,job_ids:number[])=>request<AnalysisDeletionPlan>(`/examinations/${eid}/analysis/deletions/preview`,{method:'POST',body:JSON.stringify({job_ids})}),
 batchDelete:(eid:number,job_ids:number[],revision:string)=>request<{deleted:boolean;job_ids:number[];cleanup_pending:number[]}>(`/examinations/${eid}/analysis/deletions/batch`,{method:'POST',body:JSON.stringify({job_ids,revision})},120000),
 pendingDeletions:(id:number)=>request<{pending:{id:number;job_no:string}[]}>(`/examinations/${id}/analysis/deletions`),
 retryCleanup:(id:number)=>request<{cleanup_pending:number[]}>(`/examinations/${id}/analysis/deletions/cleanup`,{method:'POST'},120000),
}
