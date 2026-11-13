import type { ImagingSummary, Modality } from '../types'
import type { LocalImagingSeries } from './localImaging'

export interface ModalityGroup { key: string; label: string; modality: Modality; seriesType: string; seriesCount: number; sliceCount: number; description: string; width: number; height: number; fileFormat: string }
const labels: Record<string, string> = { T2WI: 'T2WI', DWI: 'DWI', ADC: 'ADC', CT: 'CT', PET: 'PET' }
export function imagingGroups(summary: ImagingSummary | null, local: LocalImagingSeries[], order: string[], modalities: Modality[]): ModalityGroup[] {
  const groups = new Map<string, ModalityGroup>()
  for (const [key, t] of Object.entries(summary?.types || {})) {
    if (t.series_count && modalities.includes(t.modality as Modality)) groups.set(key, {
      key, label: labels[t.series_type] || `${t.modality} 其他`, modality: t.modality as Modality, seriesType: t.series_type,
      seriesCount: t.series_count, sliceCount: t.count, description: t.description, width: t.width, height: t.height, fileFormat: t.file_format,
    })
  }
  for (const s of local.filter(s => modalities.includes(s.modality))) {
    const key = labels[s.seriesType] ? s.seriesType : `${s.modality}:${s.seriesType}`
    const previous = groups.get(key)
    if (previous) { previous.seriesCount++; previous.sliceCount += s.sliceCount }
    else groups.set(key, { key, label: labels[s.seriesType] || `${s.modality} 其他`, modality: s.modality, seriesType: s.seriesType,
      seriesCount: 1, sliceCount: s.sliceCount, description: s.description, width: s.width, height: s.height, fileFormat: s.fileFormat })
  }
  const rank = (key: string) => order.includes(key) ? order.indexOf(key) : order.length
  return [...groups.values()].sort((a, b) => rank(a.key) - rank(b.key))
}
