import type { ReadingSource, ReadingKind } from '../../api/reading'
import { randomId } from '../randomId'

export const WORKSPACE_MANIFEST = 'pds-workspace.json'
export interface WorkspaceEntry { path: string; file: File }
export interface WorkspaceManifest {
  format: 'pds-reading-workspace'
  version: 1
  createdAt: string
  sources: {
    id: string; label: string; kind: ReadingKind
    image: { paths: string[]; name: string; dicom: boolean; sizes: number[] }
    masks: { path: string; size: number; id: string; zone: string; label: string; color?: string }[]
  }[]
  displayStates: Record<string, unknown>
}
export function workspacePath(value: string) {
  const path = value.replaceAll('\\', '/')
  if (!path || path.startsWith('/') || path.split('/').some(part => !part || part === '.' || part === '..' || /[:\0]/.test(part))) throw new Error('工作区包含不安全的文件路径')
  return path
}
export function workspaceName(value: string, fallback = 'image') {
  return value.split(/[\\/]/).pop()!.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').replace(/[. ]+$/, '').slice(0, 160) || fallback
}
export function parseWorkspaceManifest(text: string): WorkspaceManifest {
  if (text.length > 4 * 1024 * 1024) throw new Error('工作区目录文件过大')
  const data = JSON.parse(text) as WorkspaceManifest
  if (data.format !== 'pds-reading-workspace' || data.version !== 1 || !Array.isArray(data.sources) || !data.sources.length || data.sources.length > 10000) throw new Error('工作区格式或版本不支持')
  const ids = new Set<string>(), paths = new Set<string>()
  for (const source of data.sources) {
    if (typeof source.id !== 'string' || ids.has(source.id) || !['t2w','ct','pet','dwi','adc','other'].includes(source.kind) || typeof source.label !== 'string') throw new Error('工作区影像信息无效')
    ids.add(source.id)
    if (!Array.isArray(source.image?.paths) || !source.image.paths.length || source.image.paths.length > 100000 || !Array.isArray(source.image.sizes) || source.image.sizes.length !== source.image.paths.length || !Array.isArray(source.masks)) throw new Error('工作区文件目录无效')
    if (!source.image.dicom && source.image.paths.length !== 1) throw new Error('NIfTI 影像必须对应一个文件')
    const add = (path: string, size: number) => { workspacePath(path); if (paths.has(path) || !Number.isSafeInteger(size) || size < 0) throw new Error('工作区文件重复或大小无效'); paths.add(path) }
    source.image.paths.forEach((path, index) => add(path, source.image.sizes[index]))
    const masks = new Set<string>()
    for (const mask of source.masks) { if (!mask.id || masks.has(mask.id) || typeof mask.label !== 'string') throw new Error('工作区掩膜信息无效'); masks.add(mask.id); add(mask.path, mask.size) }
  }
  if (!data.displayStates || typeof data.displayStates !== 'object' || Array.isArray(data.displayStates)) data.displayStates = {}
  return data
}
/** Manifest records associations, never trusted patient IDs or executable URLs. */
export function restoredWorkspaceSource(source: WorkspaceManifest['sources'][number], image: ReadingSource['image'], masks: ReadingSource['masks']): ReadingSource {
  return { id: `local-${randomId()}`, label: source.label, kind: source.kind, stage: 'original', series_id: 0, review_status: 'local', is_current: true, editable: masks.length > 0, image, masks }
}
