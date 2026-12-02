import { parseDicom, type DataSet } from 'dicom-parser'
import { Gunzip, Inflate, inflateSync } from 'fflate'
import type { Modality } from '../types'

export interface LocalImagingSeries {
  key: string
  modality: Modality
  seriesType: string
  description: string
  sliceCount: number
  width: number
  height: number
  fileFormat: string
}
export interface LocalImagingInfo { series: LocalImagingSeries[]; unreadable: number }
// Read headers only. Large pixel arrays are never retained or decompressed in full.
const HEADER_LIMIT = 256 * 1024
const data = (bytes: Uint8Array) => new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
const safeNumber = (n: bigint) => { if (n > BigInt(Number.MAX_SAFE_INTEGER)) throw new Error('ZIP offset too large'); return Number(n) }
async function bytes(blob: Blob, start: number, length: number) {
  return new Uint8Array(await blob.slice(start, start + length).arrayBuffer())
}
async function prefix(blob: Blob, compression: 'raw' | 'gzip' | 'store', limit = HEADER_LIMIT, partial = false) {
  if (compression === 'store') return bytes(blob, 0, limit)
  const output = new Uint8Array(limit)
  let used = 0
  const accept = (chunk: Uint8Array) => {
    const part = chunk.subarray(0, limit - used)
    output.set(part, used); used += part.length
  }
  const inflater = compression === 'gzip' ? new Gunzip(accept) : new Inflate(accept)
  // Limit compressed input too: unsupported/corrupt headers fall back to server review.
  const inputLimit = Math.min(blob.size, 2 * HEADER_LIMIT)
  const chunkSize = 16 * 1024
  // ZIP members are separate Blob slices. Batch the disk reads while keeping
  // each call to the inflater bounded, including for highly compressed headers.
  const readSize = compression === 'raw' ? 128 * 1024 : chunkSize
  for (let offset = 0; offset < inputLimit && used < limit; offset += readSize) {
    const batch = await bytes(blob, offset, Math.min(readSize, inputLimit - offset))
    for (let index = 0; index < batch.length && used < limit; index += chunkSize) {
      const chunk = batch.subarray(index, index + chunkSize)
      inflater.push(chunk, !partial && offset + index + chunk.length === blob.size)
    }
  }
  return output.subarray(0, used)
}

function dicomInfo(header: Uint8Array): LocalImagingSeries | undefined {
  let ds: DataSet | undefined
  try {
    // Also support preamble-less implicit-VR files, as the server does.
    const part10 = header.length >= 132 && new TextDecoder().decode(header.subarray(128, 132)) === 'DICM'
    ds = parseDicom(header, { untilTag: 'x7fe00010', ...(part10 ? {} : { TransferSyntaxUID: '1.2.840.10008.1.2' }) })
  } catch (error) { ds = (error as { dataSet?: DataSet }).dataSet }
  if (!ds) return
  try {
    const uid = ds.string('x0020000e'), study = ds.string('x0020000d') || ''
    const rawModality = ds.string('x00080060')
    const modality: Modality | undefined = rawModality === 'MR' ? 'MRI' : rawModality === 'CT' ? 'CT' : ['PT', 'PET'].includes(rawModality || '') ? 'PET' : undefined
    const width = ds.uint16('x00280011') || 0, height = ds.uint16('x00280010') || 0
    if (!uid || !modality || !width || !height) return
    const characterSet = ds.string('x00080005') || ''
    const label = (tag: string) => {
      const element = ds!.elements[tag]
      if (!element) return ''
      const encoding = characterSet.includes('192') ? 'utf-8' : /GB18030|GBK|ISO_IR 58/.test(characterSet) ? 'gb18030' : 'windows-1252'
      return new TextDecoder(encoding).decode(ds!.byteArray.subarray(element.dataOffset, element.dataOffset + element.length)).replace(/[\0 ]+$/, '')
    }
    const description = label('x0008103e') || label('x00181030')
    const text = [description, ds.string('x00181030'), ds.string('x00080008')].join(' ').toLowerCase()
    const seriesType = modality !== 'MRI' ? modality
      : /adc|apparent diffusion/.test(text) ? 'ADC'
      : /dwi|diffusion|b-value|b=/.test(text) ? 'DWI'
      : /t2|tse|fse/.test(text) ? 'T2WI' : 'other'
    return { key: `${study}::${uid}`, modality, seriesType, description, width, height, sliceCount: 1, fileFormat: 'dicom' }
  } catch { return }
}

function niftiInfo(header: Uint8Array, name: string, modality: Modality): LocalImagingSeries | undefined {
  if (header.length < 348) return
  const view = data(header), little = [348, 540].includes(view.getInt32(0, true)), size = view.getInt32(0, little)
  if (size !== 348 && size !== 540 || header.length < size) return
  const magic = new TextDecoder().decode(header.subarray(size === 348 ? 344 : 4, size === 348 ? 348 : 8))
  if (!(size === 348 ? /^n\+1\0$/.test(magic) : /^n\+2\0$/.test(magic))) return
  const dim = (i: number) => size === 348 ? view.getInt16(40 + i * 2, little) : safeNumber(view.getBigInt64(16 + i * 8, little))
  const dimensions = dim(0)
  if (dimensions < 2 || dimensions > 4 || Array.from({ length: dimensions }, (_, i) => dim(i + 1)).some(n => n <= 0)) return
  const tokens = new Set(name.split(/[\\/]/).pop()!.replace(/\.nii(\.gz)?$/i, '').toLowerCase().split(/[^a-z0-9]+/))
  const has = (...words: string[]) => words.some(word => tokens.has(word))
  const mri = has('adc') ? 'ADC' : has('dwi', 'diff', 'diffusion') ? 'DWI' : has('t2', 't2w', 't2wi') ? 'T2WI' : undefined
  const kinds = [mri, has('ct') ? 'CT' : undefined, has('pet', 'pt', 'psma') ? 'PET' : undefined].filter(Boolean)
  const seriesType = kinds.length === 1 ? kinds[0]! : 'other'
  if (seriesType === 'other' && has('mri', 'mr')) modality = 'MRI'
  if (seriesType !== 'other') modality = seriesType === 'CT' || seriesType === 'PET' ? seriesType : 'MRI'
  return { key: name, modality, seriesType, description: name, width: dim(1), height: dim(2), sliceCount: dimensions >= 3 ? dim(3) : 1, fileFormat: 'nifti' }
}

// Walk the central directory and seek directly to each header; do not inflate an
// entire ZIP just to display its contents. Supports STORE/DEFLATE and ZIP64.
interface ZipAudit { direct: boolean; members: number; bytes: number; ratio: number }
interface ZipMember { name: string; payload: Blob; method: number; size: number }
interface ScannedArchive { file: File; audit: ZipAudit; members: ZipMember[]; direct: boolean }
export interface ImagingArchiveLimits {
  maxEntries: number
  maxUncompressedBytes?: number
  maxCompressionRatio?: number
}

function safeArchiveName(name: string) {
  return name.replaceAll('\\', '/').replace(/\/$/, '').split('/')
    .every(part => part && part !== '.' && part !== '..' && !/[:\0]/.test(part))
}

async function* zipEntries(file: File, maxEntries: number, audit?: ZipAudit) {
  const tail = await bytes(file, Math.max(0, file.size - 65557), 65557), view = data(tail)
  let end = -1
  for (let p = tail.length - 22; p >= 0; p--) {
    if (view.getUint32(p, true) === 0x06054b50 && p + 22 + view.getUint16(p + 20, true) === tail.length) { end = p; break }
  }
  if (end < 0) throw new Error('Invalid ZIP directory')
  let count = view.getUint16(end + 10, true), offset = view.getUint32(end + 16, true)
  let directorySize = view.getUint32(end + 12, true), directoryEnd = file.size - tail.length + end
  if (view.getUint16(end + 4, true) || view.getUint16(end + 6, true)) throw new Error('Multi-disk ZIP')
  if (count === 65535 || offset === 0xffffffff || directorySize === 0xffffffff) {
    const locator = data(await bytes(file, directoryEnd - 20, 20))
    if (locator.getUint32(0, true) !== 0x07064b50) throw new Error('Missing ZIP64 locator')
    directoryEnd = safeNumber(locator.getBigUint64(8, true))
    const end64 = data(await bytes(file, directoryEnd, 56))
    if (end64.getUint32(0, true) !== 0x06064b50) throw new Error('Invalid ZIP64 directory')
    count = safeNumber(end64.getBigUint64(32, true)); offset = safeNumber(end64.getBigUint64(48, true))
    directorySize = safeNumber(end64.getBigUint64(40, true))
    if (audit && (locator.getUint32(4, true) || locator.getUint32(16, true) !== 1
        || end64.getUint32(16, true) || end64.getUint32(20, true)
        || end64.getBigUint64(24, true) !== end64.getBigUint64(32, true))) audit.direct = false
  }
  else if (audit && view.getUint16(end + 8, true) !== count) audit.direct = false
  if (count > maxEntries) throw new Error('Too many ZIP entries')
  const directoryOffset = offset, spans: { start: number; end: number }[] = []
  const utf8 = new TextDecoder('utf-8', { fatal: true })
  let directoryWindow = new Uint8Array(0), windowStart = 0
  const directoryBytes = async (start: number, length: number) => {
    if (start < windowStart || start + length > windowStart + directoryWindow.length) {
      directoryWindow = await bytes(file, start, Math.max(64 * 1024, length))
      windowStart = start
    }
    return directoryWindow.subarray(start - windowStart, start - windowStart + length)
  }
  for (let index = 0; index < count; index++) {
    const h = data(await directoryBytes(offset, 46))
    if (h.getUint32(0, true) !== 0x02014b50) throw new Error('Invalid ZIP entry')
    const nameSize = h.getUint16(28, true), extraSize = h.getUint16(30, true)
    const fields = await directoryBytes(offset + 46, nameSize + extraSize)
    const nameBytes = fields.subarray(0, nameSize), flags = h.getUint16(8, true)
    let name: string
    try { name = utf8.decode(nameBytes) }
    catch { name = new TextDecoder().decode(nameBytes); if (audit) audit.direct = false }
    let packed = h.getUint32(20, true), size = h.getUint32(24, true), position = h.getUint32(42, true)
    const extra = data(fields.subarray(nameSize))
    for (let p = 0; p + 4 <= extra.byteLength;) {
      const tag = extra.getUint16(p, true), length = extra.getUint16(p + 2, true)
      if (tag === 1) {
        let q = p + 4
        if (size === 0xffffffff) { size = safeNumber(extra.getBigUint64(q, true)); q += 8 }
        if (packed === 0xffffffff) { packed = safeNumber(extra.getBigUint64(q, true)); q += 8 }
        if (position === 0xffffffff) position = safeNumber(extra.getBigUint64(q, true))
      }
      p += 4 + length
    }
    offset += 46 + nameSize + extraSize + h.getUint16(32, true)
    const directory = name.endsWith('/')
    const ignored = /(^|\/)\.|^__MACOSX\//.test(name)
    if (audit) {
      if (!safeArchiveName(name) || (!(flags & 0x800) && nameBytes.some(byte => byte >= 128))) audit.direct = false
      if (!directory) {
        audit.members++
        audit.bytes += size
        audit.ratio = Math.max(audit.ratio, size / Math.max(packed, 1))
        if ((flags & ~0x80e) || (ignored !== name.startsWith('__MACOSX'))) audit.direct = false
      }
    }
    if (directory || ignored) continue
    if (flags & 1) { yield { name, content: undefined }; continue }
    const localBytes = await bytes(file, position, audit?.direct ? 30 + nameSize : 30)
    const local = data(localBytes), method = h.getUint16(10, true)
    if (local.getUint32(0, true) !== 0x04034b50) throw new Error('Invalid ZIP local header')
    const start = position + 30 + local.getUint16(26, true) + local.getUint16(28, true)
    if (start + packed > file.size) throw new Error('ZIP entry exceeds file size')
    if (audit?.direct) {
      const localName = localBytes.subarray(30, 30 + local.getUint16(26, true))
      audit.direct = (method === 0 || method === 8) && (method !== 0 || packed === size)
        && local.getUint16(6, true) === flags && local.getUint16(8, true) === method
        && local.getUint16(26, true) === nameSize
        && localName.length === nameBytes.length && localName.every((byte, index) => byte === nameBytes[index])
        && start + packed <= directoryOffset
      spans.push({ start: position, end: start + packed })
    }
    const payload = file.slice(start, start + packed)
    yield { name, payload, method, size, content: method === 0 || method === 8 ? await prefix(payload, method === 0 ? 'store' : 'raw') : undefined }
  }
  if (audit?.direct) {
    spans.sort((left, right) => left.start - right.start)
    audit.direct = offset === directoryEnd && offset - directoryOffset === directorySize
      && spans.every((span, index) => index === 0 || spans[index - 1]!.end <= span.start)
  }
}

export async function readLocalImaging(files: File[], suggestedModality: Modality, maxEntries = 100000): Promise<LocalImagingInfo> {
  const groups = new Map<string, LocalImagingSeries>()
  let unreadable = 0
  const add = (header: Uint8Array | undefined, name: string, sourceKey: string) => {
    if (!header) { unreadable++; return }
    const info = /\.nii(\.gz)?$/i.test(name) ? niftiInfo(header, name, suggestedModality) : dicomInfo(header)
    if (!info) { unreadable++; return }
    if (info.fileFormat === 'nifti') info.key = sourceKey
    const previous = groups.get(info.key)
    if (previous && info.fileFormat === 'dicom') previous.sliceCount += info.sliceCount
    else groups.set(info.key, info)
  }
  for (const [fileIndex, file] of files.entries()) {
    try {
      if (/\.zip$/i.test(file.name)) {
        // A malformed archive must not leave an incomplete set of local cards.
        const snapshot = new Map([...groups].map(([key, value]) => [key, { ...value }]))
        try {
          for await (const entry of zipEntries(file, maxEntries)) {
            // ZIP 扫描只返回条目前缀，不能把截断的 gzip 当作完整流校验尾部。
            if (/\.nii\.gz$/i.test(entry.name) && entry.content) add(await prefix(new Blob([entry.content as Uint8Array<ArrayBuffer>]), 'gzip', 540, true), entry.name, `${fileIndex}:${entry.name}`)
            else add(entry.content, entry.name, `${fileIndex}:${entry.name}`)
          }
        } catch { groups.clear(); for (const [key, value] of snapshot) groups.set(key, value); unreadable++ }
      } else {
        const gzip = /\.nii\.gz$/i.test(file.name)
        add(await prefix(file, gzip ? 'gzip' : 'store', /\.nii(\.gz)?$/i.test(file.name) ? 540 : HEADER_LIMIT), file.name, `${fileIndex}:${file.webkitRelativePath || file.name}`)
      }
    } catch { unreadable++ }
  }
  return { series: [...groups.values()], unreadable }
}

/** Validate real headers before upload, including individual members of mixed archives. */
export async function filterImagingFiles(files: File[], modality: Modality, limits: ImagingArchiveLimits) {
  const { maxEntries, maxUncompressedBytes, maxCompressionRatio } = limits
  const accepted: File[] = [], archives: File[] = [], groups = new Map<string, LocalImagingSeries>()
  const scanned: (File | ScannedArchive)[] = []
  const isNifti = (name: string) => /\.nii(\.gz)?$/i.test(name)
  let skipped = 0, inspected = 0, archiveMembers = 0, archiveBytes = 0
  const recordArchivePayload = (members: number, bytes: number) => {
    archiveMembers += members
    archiveBytes += bytes
    if (archiveMembers > maxEntries) throw new Error('归档文件数量超过上限')
    if (maxUncompressedBytes !== undefined && archiveBytes > maxUncompressedBytes) throw new Error('归档解压后大小超过上限')
  }
  const inspect = async (header: Uint8Array | undefined, name: string) => {
    if (!header) return false
    if (/\.nii\.gz$/i.test(name)) header = await prefix(new Blob([header as Uint8Array<ArrayBuffer>]), 'gzip', 540, true)
    const info = /\.nii(\.gz)?$/i.test(name) ? niftiInfo(header, name, modality) : dicomInfo(header)
    if (!info) return false
    // PET/CT is one import group; retain each series' detected modality.
    const matches = modality === 'MRI' ? info.modality === 'MRI' : info.modality === 'CT' || info.modality === 'PET'
    if (!matches) return false
    const previous = groups.get(info.key)
    if (previous && info.fileFormat === 'dicom') previous.sliceCount += info.sliceCount
    else groups.set(info.key, info)
    return true
  }
  for (const file of files) {
    if (/\.zip$/i.test(file.name)) {
      const audit = { direct: maxUncompressedBytes !== undefined && maxCompressionRatio !== undefined, members: 0, bytes: 0, ratio: 0 }
      const members: ZipMember[] = []
      let allAccepted = true
      for await (const entry of zipEntries(file, maxEntries, audit)) {
        if (++inspected > maxEntries) throw new Error('归档文件数量超过上限')
        let valid = false
        try { valid = await inspect(entry.content, entry.name) } catch { /* Invalid members are filtered individually. */ }
        if (!valid || !entry.payload) { skipped++; allAccepted = false; continue }
        members.push({ name: entry.name, payload: entry.payload, method: entry.method, size: entry.size })
      }
      if (!members.length) continue
      const direct = audit.direct && allAccepted && !members.some(member => isNifti(member.name))
          && maxCompressionRatio !== undefined && audit.ratio <= maxCompressionRatio
      scanned.push({ file, audit, members, direct })
    } else {
      if (++inspected > maxEntries) throw new Error('归档文件数量超过上限')
      let valid = false
      try {
        // Compressed NIfTI needs only its header for classification.
        const header = await bytes(file, 0, HEADER_LIMIT)
        valid = await inspect(header, file.name)
      } catch { /* Invalid files are filtered individually. */ }
      if (!valid) { skipped++; continue }
      scanned.push(file)
    }
  }
  const scannedArchives = scanned.filter((item): item is ScannedArchive => !(item instanceof File))
  // Repacking mixed DICOM input as one ZIP preserves the existing order used
  // by the server to deduplicate SOP instances across input files. The server
  // still validates the original ZIP members and CRCs on the direct path.
  const direct = maxUncompressedBytes !== undefined && scanned.every(item => item instanceof File ? isNifti(item.name) : item.direct)
    && scannedArchives.reduce((sum, item) => sum + item.audit.members, 0) <= maxEntries
    && scannedArchives.reduce((sum, item) => sum + item.audit.bytes, 0) <= maxUncompressedBytes
  for (const item of scanned) {
    if (item instanceof File) {
      if (!isNifti(item.name)) recordArchivePayload(1, item.size)
      accepted.push(item)
    } else if (direct) {
      archives.push(item.file)
    } else {
      for (const member of item.members) {
        if (!isNifti(member.name)) recordArchivePayload(1, member.size)
        const content = member.method === 0 ? member.payload : new Blob([inflateSync(new Uint8Array(await member.payload.arrayBuffer())) as Uint8Array<ArrayBuffer>])
        accepted.push(new File([content], `${accepted.length}_${member.name.split(/[\\/]/).pop()!}`))
      }
    }
  }
  return { files: accepted, archives, local: { series: [...groups.values()], unreadable: skipped } }
}
