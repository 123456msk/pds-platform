import type { MaskSaveResult, ReadingSource } from '../../api/reading'

export function usesServerPlanes(source: ReadingSource): boolean {
  const image = source.image
  // CT and PET are read repeatedly during one session. Stage them once so
  // scrolling is independent of network latency.
  return source.stage === 'original' && source.kind !== 'ct' && source.kind !== 'pet'
    && !source.editable && image.streamable === true && !!image.url && !image.file && !image.dicomFiles?.length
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
export function confirmsReadingSource(mode: ReadingEntryMode, jobId: unknown, source: ReadingSource | null): boolean {
  return mode === 'review' && !!source?.job_id && source.job_id === readingJobId(jobId) && source.is_current
    && (source.stage === 'segmentation' || source.stage === 'alignment')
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
      item.editable = item.is_current && ['segmentation', 'alignment'].includes(item.stage) && item.masks.length === 3
    }
  }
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
    const visible = Array.isArray(state.visibleMaskIds) ? ids.filter(id => (state.visibleMaskIds as unknown[]).includes(id)) : ids
    displayStates[source.id] = { ...state, selectedMaskId: added[0], visibleMaskIds: [...new Set([...visible, ...added])] }
    changed.push(source.id)
  }
  return changed
}
