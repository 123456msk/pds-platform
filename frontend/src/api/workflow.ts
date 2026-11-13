import { request } from './client'
import type { ReadingGeometry } from './reading'
import type { NativeAnalysisRange } from '../utils/analysisRanges'
export interface ModelOption {id:string;name:string;description:string;version:string;ready:boolean;problems:string[]}
export interface ModelStage {id:string;name:string;default_id:string;options:ModelOption[]}
export interface AnalysisJob {phase?:string;spatial_contract?:string;spatial_compatible?:boolean;created_at?:string;finished_at?:string;ranges?:{mri_range?:NativeAnalysisRange;ct_range?:NativeAnalysisRange};id:number;job_no:string;status:string;stage:string;progress:number;error:string;provider_snapshot:Record<string,{id:string;version:string}>;result:{phase?:string;review_status?:string;prediction?:{probability_percent:number};artifacts?:{id:string;filename:string}[]}}
export interface Workflow {exam_number:string;patient_name:string;patient_id:number;status_label:string;archived:boolean;images_reviewed:boolean;analysis_enabled:boolean;images_pending:number;active_imports:number;problems:string[];selected_series:Record<string,number|null>;clinical:{psa?:number;ft_psa?:number};series:{id:number;series_type:string;description:string;shape:number[];geometry?:ReadingGeometry;can_analyze:boolean}[];model_stages:ModelStage[];stages:Record<string,AnalysisJob>;jobs:AnalysisJob[];report:{id:number;status:string;summary:string;risk_level:string}|null;cards:{key:string;title:string;status:string;enabled:boolean}[]}
export interface AnalysisDeletionPlan {already_deleted:boolean;job_id:number;revision:string;jobs:{id:number;job_no:string;phase:string;status:string;is_selected:boolean}[];reports:{id:number;status:string}[];blocked:boolean;reasons:string[];cleanup_pending:boolean}
export function canEnterAnalysis(workflow: Workflow | undefined, importing = false) {
 return !importing && workflow?.images_reviewed === true && workflow.analysis_enabled === true
}
export const workflowApi={
 get:(id:number)=>request<Workflow>(`/examinations/${id}/workflow`),
 action:<T=Workflow>(id:number,path:string,data?:unknown,method='POST')=>request<T>(`/examinations/${id}/${path}`,{method,body:data===undefined?undefined:JSON.stringify(data)},120000),
 confirm:(id:number)=>request(`/analysis-jobs/${id}/confirm`,{method:'POST'}),
 cancel:(id:number)=>request(`/analysis-jobs/${id}/cancel`,{method:'POST'}),
 deletionPlan:(id:number)=>request<AnalysisDeletionPlan>(`/analysis-jobs/${id}/deletion`),
 delete:(id:number,revision:string)=>request<{deleted:boolean;job_ids:number[];cleanup_pending:number[]}>(`/analysis-jobs/${id}`,{method:'DELETE',body:JSON.stringify({revision})},120000),
 pendingDeletions:(id:number)=>request<{pending:{id:number;job_no:string}[]}>(`/examinations/${id}/analysis/deletions`),
 retryCleanup:(id:number)=>request<{cleanup_pending:number[]}>(`/examinations/${id}/analysis/deletions/cleanup`,{method:'POST'},120000),
}
