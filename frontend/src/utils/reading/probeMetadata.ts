import type { ReadingSource } from '../../api/reading'
import type { ReadingProbe } from './types'
import { headToFootAxis, headToFootSlice } from './headToFoot'

/** The same physical order used for alignment ranges, independent of original acquisition labels. */
export function probeHeadToFootSlice(source: ReadingSource | null, probe: ReadingProbe | null) {
  if (!source || !probe?.inside || probe.sourceId !== source.id) return null
  const order = headToFootAxis(source.image.geometry)
  if (order) return headToFootSlice(probe.ijk[order.axis], order)
  return probe.headToFoot ?? null
}

/** Original acquisition labels are distinct from native IJK and analysis ordinals. */
export function originalDicomSlice(source: ReadingSource | null, probe: ReadingProbe | null) {
  const provenance = source?.image.slice_provenance
  if (!probe?.inside || probe.sourceId !== source?.id || !provenance) return null
  const volume = provenance.volumes[probe.frameIndex]
  const index = probe.ijk[provenance.axis]
  if (!volume || !Number.isInteger(index)) return null
  const instance = volume.instance_numbers[index]
  if (instance === null || instance === undefined || String(instance).trim() === '') return null
  return { instance, frame: volume.frame_numbers?.[index] }
}
