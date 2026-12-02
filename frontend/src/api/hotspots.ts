import { request } from './client'
export type Suspicion = 'unassessed' | 'low' | 'intermediate' | 'high'
export interface HotspotCandidate { id:string;label:number;zone:string;volume_mm3:number;peak_value:number;mean_value:number;peak_percentile:number;target_lps_mm:number[];pet_lps_mm:number[];mri_index:number[];slice:number;included:boolean;suspicion:Suspicion }
export interface HeatmapTarget { id:string;slice:number;mri_index:number[];target_lps_mm:number[];pet_lps_mm:number[];peak_value:number;volume_mm3:number;included:boolean }
export interface HotspotResult {
  status:string;revision?:string;review_revision?:string;source_job_id?:number;alignment_job_id?:number
  can_generate:boolean;retry_available?:boolean;stage?:string;error?:string;notice:string
  display_mode?:'heatmap'|'candidates';heatmap_range?:[number,number];default_slice?:number;empty_signal?:boolean
  coverage_fraction?:number;mask_voxel_count?:number
  targets?:HeatmapTarget[];targets_status?:'pending'|'running'|'ready'|'failed';targets_error?:string;targets_revision?:string
  candidates:HotspotCandidate[];slices?:number;elapsed_seconds?:number;threshold?:number;intensity_label?:string
  targets_elapsed_seconds?:number;timings_seconds?:Record<string,number>
  mri_size?:number[];mri_to_pet_lps?:number[][];source_hashes?:Record<string,string>
  confirmed_at?:string;manual_mask_revision?:boolean;parameters?:{percentile?:number;minimum_volume_mm3?:number}
}
export const hotspotsApi = {
  get:(id:number)=>request<HotspotResult>(`/examinations/${id}/hotspots`),
  generate:(id:number,source_job_id:number,force=false)=>request<HotspotResult>(`/examinations/${id}/hotspots`,{method:'POST',body:JSON.stringify({source_job_id,force})}),
  targets:(id:number,revision:string)=>request<HotspotResult>(`/examinations/${id}/hotspots/targets`,{method:'POST',body:JSON.stringify({revision})}),
}
