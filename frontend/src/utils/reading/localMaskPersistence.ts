import type { ReadingSource } from '../../api/reading'
import { bakeEditedMaskFiles } from './maskTranslation'
import { releaseMaskWorkFiles, stageBakedLocalMasks, markLocalMaskFileWritten } from './maskFiles'
import { getMaskDraft, markSourceMasksSaved } from './maskDrafts'
import { clearBakedExternalEdits } from './externalMasks'
import { chooseMaskTargets, writeMaskTarget } from './localFileAccess'

interface SaveOptions {
  signal?: AbortSignal
  imageFiles?: File[]
  onProgress?: (message: string) => void
  onSourceSaved?: (id: string) => void
}
/** Save masks to their opened paths; source image files are never rewritten. */
export async function saveLocalSourceMasks(sources: ReadingSource[], options: SaveOptions = {}) {
  const files = sources.flatMap(source => source.masks.map(mask => mask.file!))
  if (files.some(file => !file)) throw new Error('本地 Mask 文件不完整，请重新打开')
  const targets = await chooseMaskTargets(files, options.imageFiles || sources.flatMap(source => source.image.dicomFiles || (source.image.file ? [source.image.file] : [])))
  let count = 0
  for (const source of sources) {
    if (options.signal?.aborted) throw new DOMException('保存已取消', 'AbortError')
    options.onProgress?.(`正在生成 ${source.label} 的 Mask…`)
    const baked = await bakeEditedMaskFiles(source)
    try {
      // Baked files contain every brush/move change. Retain them even if an external write fails.
      // This also avoids rereading File snapshots invalidated by a successful partial write.
      stageBakedLocalMasks(source.id, new Map(baked.map(mask => [mask.id, mask.file])))
      clearBakedExternalEdits(source, baked.map(mask => mask.id), true)
      for (const mask of baked) {
        const draft = getMaskDraft(source.id, mask.id)
        draft.history.restore({ baseline: new Map(), values: new Map(), undo: [], redo: [] }); draft.revision.value++
      }
      for (const mask of baked) {
        const original = source.masks.find(value => (value.id || value.zone) === mask.id)!.file!
        const target = targets.find(value => value.file === original)!
        options.onProgress?.(`正在写回 ${target.name}…`)
        await writeMaskTarget(target, mask.file, options.signal)
        markLocalMaskFileWritten(source.id, mask.id, mask.file); count++
      }
      markSourceMasksSaved(source.id)
      options.onSourceSaved?.(source.id)
    } finally { releaseMaskWorkFiles(baked.map(mask => mask.file)) }
  }
  return { count }
}
