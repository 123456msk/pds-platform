import type { MaskSaveResult, ReadingSource } from '../../api/reading'

export function usesServerPlanes(source: ReadingSource): boolean {
  const image = source.image
  // Original remote images must open from a header and the selected plane,
  // including large CT/PET studies. Preparing a whole volume before the first
  // slice delays opening and competes with importing for browser resources.
  return source.stage === 'original' && !source.editable
    && image.streamable === true && !!image.url && !image.file && !image.dicomFiles?.length
}

export type ReadingEntryMode = 'local' | 'view' | 'review' | 'history'
export function readingJobId(value: unknown): number | undefined {
  if (typeof value !== 'string' || !/^[1-9]\d*$/.test(value)) return undefined
  const id = Number(value)
  return Number.isSafeInteger(id) ? id : undefined
}
export function readingEntryMode(external: boolean, mode: unknown, jobId: unknown): ReadingEntryMode {
  if (external) return 'local'
  if (mode === 'history') return 'history'
  return mode === 'review' && readingJobId(jobId) !== undefined ? 'review' : 'view'
}
export function persistedReadingSource(source: ReadingSource, savedIds: Map<string, string>): ReadingSource {
  return { ...source, id: savedIds.get(source.id) || source.id }
}
/** Advance server IDs while keeping the mounted renderer and cached draft identity. */
export function applySavedSourceLineage(sources: ReadingSource[], previousJob: number | undefined, saved: MaskSaveResult, savedIds: Map<string, string>) {
  const currentIds = new Set(Object.values(saved.workflow.stages).map(job => job.id))
  for (const item of sources) {
    if (previousJob && item.job_id === previousJob) {
      savedIds.set(item.id, `job-${saved.job_id}-${item.kind}`)
      item.job_id = saved.job_id
      item.review_status = saved.review_status
      item.mask_revision = saved.mask_revision
    }
    if (item.job_id) {
      item.is_current = currentIds.has(item.job_id)
      const zones = item.stage === 'segmentation' && item.kind === 'ct' ? ['wg'] : ['wg', 'pz', 'tz']
      item.editable = item.is_current && ['segmentation', 'alignment'].includes(item.stage)
        && item.masks.length === zones.length && zones.every(zone => item.masks.some(mask => mask.zone === zone))
    }
  }
}

export function initialMaskId(source?: ReadingSource | null): string {
  const masks = source?.masks ?? []
  const first = masks.find(mask => mask.zone === 'wg')
    ?? masks.find(mask => /完整前列腺|全腺|(?:^|[\s_.-])(?:wg|whole[\s_.-]*gland)(?=$|[\s_.-])/i.test(mask.label || mask.name))
    ?? masks[0]
  return first?.id || first?.zone || ''
}

/** Register new local layers before publishing sources, so source watchers restore their visibility. */
export function revealAddedLocalMasks(previous: ReadingSource[], incoming: ReadingSource[], displayStates: Record<string, unknown>): string[] {
  const before = new Map(previous.map(source => [source.id, new Set(source.masks.map(mask => mask.id || mask.zone))]))
  const changed: string[] = []
  for (const source of incoming) {
    const ids = source.masks.map(mask => mask.id || mask.zone)
    const added = ids.filter(id => !before.get(source.id)?.has(id))
    if (!added.length) continue
    const stored = displayStates[source.id]
    const state = stored && typeof stored === 'object' && !Array.isArray(stored) ? stored as Record<string, unknown> : {}
    const initial = !before.get(source.id)?.size
    const first = initialMaskId(source)
    const visible = Array.isArray(state.visibleMaskIds) ? ids.filter(id => (state.visibleMaskIds as unknown[]).includes(id)) : [first]
    displayStates[source.id] = { ...state, selectedMaskId: initial ? first : added[0],
      visibleMaskIds: initial ? [first] : [...new Set([...visible, ...added])] }
    changed.push(source.id)
  }
  return changed
}
