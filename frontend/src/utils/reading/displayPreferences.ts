import type { ReadingColorMap } from './colorMaps'

const colorMaps = new Map<string, ReadingColorMap>()

export function getSourceColorMap(source?: { id: string; kind: string } | null): ReadingColorMap {
  return source ? colorMaps.get(source.id) ?? (source.kind === 'pet' ? 'pet-hot' : 'grayscale') : 'grayscale'
}

export function setSourceColorMap(id: string, value: ReadingColorMap) {
  colorMaps.delete(id); colorMaps.set(id, value)
  while (colorMaps.size > 128) colorMaps.delete(colorMaps.keys().next().value!)
}

export function clearSourceDisplayPreferences(id: string) { colorMaps.delete(id) }
export function clearDisplayPreferences() { colorMaps.clear() }
