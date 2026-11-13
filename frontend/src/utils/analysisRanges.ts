import type { ReadingGeometry } from '../api/reading'
import { headToFootAxis } from './reading/headToFoot'

/** Native indices are zero based. Displayed ranges use patient-Z head-to-foot ordinals. */
export interface NativeAnalysisRange {
  start: number
  end: number
  axis?: number
  grid_id?: string
  head_to_foot_range?: { start: number; end: number; index_base: 1; order: 'head_to_foot'; first_center_z_mm?: number; last_center_z_mm?: number }
  boundary_z_mm?: [number, number]
}
export interface DisplayAnalysisRange { start: number; end: number }
export interface AnalysisAxis { axis: 0 | 1 | 2; reverse: boolean; count: number }

export function analysisAxis(geometry?: ReadingGeometry): AnalysisAxis | undefined {
  const value = headToFootAxis(geometry)
  if (!geometry?.spatial_verified || !geometry.grid_id || !value || ![0, 1, 2].includes(value.axis ?? -1)
    || typeof value.reverse !== 'boolean' || !Number.isInteger(value.count) || (value.count ?? 0) < 1
    || geometry.shape[value.axis!] !== value.count) return undefined
  // Canonical backend volumes share one axial storage order. Legacy/local
  // volumes keep their explicit mapping rather than being silently relabelled.
  if (geometry.contract_version === 'canonical-lpi-mm-v3'
    && (geometry.canonical_orientation !== 'LPI' || value.axis !== 2 || value.reverse)) return undefined
  return value as AnalysisAxis
}

export function toNativeRange(start: number, end: number, geometry?: ReadingGeometry): NativeAnalysisRange {
  const axis = analysisAxis(geometry)
  if (!axis || !geometry) throw new Error('影像空间信息尚未确认，请先完成核查')
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start || end > axis.count)
    throw new Error('请选择影像内有效的起止层')
  return { start: axis.reverse ? axis.count - end : start - 1,
    end: axis.reverse ? axis.count - start : end - 1, axis: axis.axis, grid_id: geometry.grid_id }
}

/** Legacy ranges explicitly refer to native axis 2; do not reinterpret other axes. */
export function toDisplayRange(range: NativeAnalysisRange | undefined, geometry?: ReadingGeometry): DisplayAnalysisRange | undefined {
  const axis = analysisAxis(geometry)
  if (!range || !axis || !geometry || (range.axis ?? 2) !== axis.axis
    || (geometry.contract_version === 'canonical-lpi-mm-v3' && !range.grid_id)
    || (range.grid_id && range.grid_id !== geometry.grid_id) || !Number.isInteger(range.start)
    || !Number.isInteger(range.end) || range.start < 0 || range.end < range.start || range.end >= axis.count) return undefined
  return { start: axis.reverse ? axis.count - range.end : range.start + 1,
    end: axis.reverse ? axis.count - range.start : range.end + 1 }
}

export function sameNativeRange(left: NativeAnalysisRange, right: NativeAnalysisRange): boolean {
  return left.start === right.start && left.end === right.end && (left.axis ?? 2) === (right.axis ?? 2)
    && (!left.grid_id || !right.grid_id || left.grid_id === right.grid_id)
}
