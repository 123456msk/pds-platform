import * as dicom from 'dicom-parser'
import { Inflate } from 'pako'
import { decodeCompressed } from './dicomCodecs'
import type { DicomPixelRequest } from './dicomPixelTypes'

const MAX_INSTANCE_BYTES = 512 * 1024 * 1024, CACHE_INSTANCE_BYTES = 32 * 1024 * 1024
const HEADER_LIMITS = [2, 4, 8, 16, 32].map(value => value * 1024 * 1024)
let source = '', file: File | undefined, cached: dicom.DataSet | undefined
const nativeSyntaxes = new Set(['1.2.840.10008.1.2', '1.2.840.10008.1.2.1', '1.2.840.10008.1.2.2'])
function inflate(data: Uint8Array, limit: number) {
  const chunks: Uint8Array[] = []; let length = 0
  const decoder = new Inflate({ raw: true, chunkSize: 65536 })
  decoder.onData = chunk => { length += chunk.byteLength; if (length > limit) throw new Error('DICOM 解压后超过单实例读取上限'); chunks.push(chunk) }
  decoder.push(data, true)
  if (decoder.err) throw new Error(decoder.msg || 'DICOM Deflate 数据损坏')
  const result = new Uint8Array(length); let position = 0
  for (const chunk of chunks) { result.set(chunk, position); position += chunk.length }
  return result
}
function parse(bytes: Uint8Array, syntax: string, prefix: boolean) {
  const part10 = bytes.length >= 132 && String.fromCharCode(...bytes.subarray(128, 132)) === 'DICM'
  try {
    return dicom.parseDicom(bytes, { ...(part10 ? {} : { TransferSyntaxUID: syntax }), ...(prefix ? { untilTag: 'x7fe00010' } : {}),
      inflater: (all, position) => { const body = inflate(all.subarray(position), MAX_INSTANCE_BYTES - position), result = new Uint8Array(position + body.length); result.set(all.subarray(0, position)); result.set(body, position); return result } })
  } catch (error) {
    const partial = (error as { dataSet?: dicom.DataSet }).dataSet
    if (prefix && partial && (partial.elements.x7fe00010 || partial.elements.x7fe00008 || partial.elements.x7fe00009)) return partial
    throw error
  }
}
async function dataset(request: DicomPixelRequest) {
  if (request.source !== source) { source = request.source; file = request.file; cached = undefined }
  if (!file) throw new Error('DICOM 源文件已释放')
  if (file.size > MAX_INSTANCE_BYTES) throw new Error('单个 DICOM 文件超过 512 MiB，请拆分多帧实例后导入')
  if (cached) return cached
  if (nativeSyntaxes.has(request.syntax)) {
    // Enhanced functional groups can occupy several MiB. Expand only the header;
    // native pixels are subsequently read with a separate exact File.slice range.
    for (const limit of HEADER_LIMITS) {
      try {
        const result = parse(new Uint8Array(await file.slice(0, limit).arrayBuffer()), request.syntax, true)
        if (result.elements.x7fe00010 || result.elements.x7fe00008 || result.elements.x7fe00009) { cached = result; return result }
      } catch (error) { if (file.size <= limit || limit === HEADER_LIMITS.at(-1)) throw error }
      if (file.size <= limit) break
    }
    throw new Error('DICOM 未找到像素数据，或头信息超过 32 MiB')
  }
  const result = parse(new Uint8Array(await file.arrayBuffer()), request.syntax, false)
  if (result.byteArray.byteLength <= CACHE_INSTANCE_BYTES) cached = result
  return result
}
const firstItem = (ds: dicom.DataSet | undefined, tag: string) => ds?.elements[tag]?.items?.[0]?.dataSet
function number(ds: dicom.DataSet | undefined, tag: string) {
  const text = ds?.string(tag)?.split('\\')[0]
  if (!text) return undefined
  const value = Number(text); return Number.isFinite(value) ? value : undefined
}
function frameNumber(ds: dicom.DataSet, frame: number, sequence: string, tag: string) {
  return number(firstItem(ds.elements.x52009230?.items?.[frame]?.dataSet, sequence), tag) ??
    number(firstItem(firstItem(ds, 'x52009229'), sequence), tag) ?? number(ds, tag)
}
function encapsulated(ds: dicom.DataSet, frame: number, frames: number) {
  const element = ds.elements.x7fe00010
  if (!element?.encapsulatedPixelData || !element.fragments?.length) throw new Error('DICOM 压缩像素分片不完整')
  if (element.basicOffsetTable?.length) return dicom.readEncapsulatedImageFrame(ds, element, frame)
  const extended = ds.elements.x7fe00001
  if (extended && extended.length >= frames * 8) {
    const view = new DataView(ds.byteArray.buffer, ds.byteArray.byteOffset + extended.dataOffset, extended.length)
    const offsets = Array.from({ length: frames }, (_, index) => Number(view.getBigUint64(index * 8, true)))
    if (offsets.some(value => !Number.isSafeInteger(value))) throw new Error('DICOM 压缩像素偏移超出范围')
    return dicom.readEncapsulatedImageFrame(ds, element, frame, offsets)
  }
  if (frames === element.fragments.length) return dicom.readEncapsulatedPixelDataFromFragments(ds, element, frame, 1)
  if (frames === 1) return dicom.readEncapsulatedPixelDataFromFragments(ds, element, 0, element.fragments.length)
  return dicom.readEncapsulatedImageFrame(ds, element, frame, dicom.createJPEGBasicOffsetTable(ds, element))
}
function rle(data: Uint8Array, count: number, bits: number) {
  if (![1, 8, 16, 32].includes(bits) || data.byteLength < 64) throw new Error('不支持的 RLE 像素格式')
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength), segments = view.getUint32(0, true), bytes = Math.ceil(bits / 8)
  if (segments !== bytes) throw new Error('RLE 分片数量与灰度位深不一致')
  const unpackedCount = bits === 1 ? Math.ceil(count / 8) : count, raw = new Uint8Array(unpackedCount * bytes)
  for (let segment = 0; segment < segments; segment++) {
    let input = view.getUint32((segment + 1) * 4, true), output = 0
    const end = segment + 1 < segments ? view.getUint32((segment + 2) * 4, true) : data.length
    if (input < 64 || input >= end || end > data.length) throw new Error('RLE 分片偏移无效')
    while (input < end && output < unpackedCount) {
      const run = view.getInt8(input++)
      if (run >= 0) {
        const length = run + 1
        if (input + length > end || output + length > unpackedCount) throw new Error('RLE 数据不完整')
        for (let i = 0; i < length; i++) raw[(output++ * bytes) + bytes - segment - 1] = data[input++]!
      } else if (run >= -127) {
        const length = 1 - run
        if (input >= end || output + length > unpackedCount) throw new Error('RLE 数据不完整')
        const value = data[input++]!
        for (let i = 0; i < length; i++) raw[(output++ * bytes) + bytes - segment - 1] = value
      }
    }
    if (output !== unpackedCount) throw new Error('RLE 像素数量不完整')
  }
  return raw
}
export async function decodeDicomPixelRequest(request: DicomPixelRequest) {
  const ds = await dataset(request), rows = ds.uint16('x00280010') || 0, columns = ds.uint16('x00280011') || 0
  const bits = ds.uint16('x00280100') || 16, stored = ds.uint16('x00280101') || bits, high = ds.uint16('x00280102') ?? stored - 1
  const signed = ds.uint16('x00280103') === 1, samples = ds.uint16('x00280002') || 1, frames = Number(ds.string('x00280008') || 1), count = rows * columns
  if (!count || count > 64 * 1024 * 1024 || samples !== 1 || ![1, 8, 16, 32, 64].includes(bits) || stored < 1 || stored > bits || high + 1 < stored || high >= bits || !Number.isSafeInteger(frames) || request.frame < 0 || request.frame >= frames) throw new Error('DICOM 像素类型、帧号或尺寸无效')
  const tag = ds.elements.x7fe00010 ? 'x7fe00010' : ds.elements.x7fe00008 ? 'x7fe00008' : 'x7fe00009'
  const element = ds.elements[tag]
  if (!element) throw new Error('DICOM 缺少像素数据')
  const float = tag !== 'x7fe00010', little = request.syntax !== '1.2.840.10008.1.2.2'
  if ((float && bits !== (tag === 'x7fe00008' ? 32 : 64)) || (!float && bits === 64)) throw new Error('DICOM 像素位深与数据类型不一致')
  let read: (index: number) => number, native = nativeSyntaxes.has(request.syntax) || request.syntax === '1.2.840.10008.1.2.1.99'
  if (native || request.syntax === '1.2.840.10008.1.2.1.98' || request.syntax === '1.2.840.10008.1.2.8.1' || request.syntax === '1.2.840.10008.1.2.5') {
    let bytes: Uint8Array, bitOffset = 0
    if (native) {
      const startBit = request.frame * count * bits, offset = Math.floor(startBit / 8), length = Math.ceil((startBit % 8 + count * bits) / 8)
      bitOffset = startBit % 8
      if (offset + length > element.length) throw new Error('DICOM 原始帧不完整')
      bytes = nativeSyntaxes.has(request.syntax) ? new Uint8Array(await file!.slice(element.dataOffset + offset, element.dataOffset + offset + length).arrayBuffer()) : ds.byteArray.subarray(element.dataOffset + offset, element.dataOffset + offset + length)
    } else {
      const encoded = encapsulated(ds, request.frame, frames)
      bytes = request.syntax === '1.2.840.10008.1.2.5' ? rle(encoded, count, bits) : request.syntax === '1.2.840.10008.1.2.8.1' ? inflate(encoded, Math.ceil(count * bits / 8)) : encoded
      native = true
    }
    if (bytes.length < Math.ceil((bitOffset + count * bits) / 8)) throw new Error('DICOM 原始像素数量不完整')
    const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
    read = index => bits === 1 ? (bytes[Math.floor((bitOffset + index) / 8)]! >> ((bitOffset + index) % 8)) & 1 : float ? bits === 64 ? view.getFloat64(index * 8, little) : view.getFloat32(index * 4, little) : bits === 8 ? view.getUint8(index) : bits === 16 ? view.getUint16(index * 2, little) : view.getUint32(index * 4, little)
  } else {
    const raw = await decodeCompressed(encapsulated(ds, request.frame, frames), request.syntax, columns, rows, bits, signed)
    if (raw.length !== count) throw new Error('DICOM 解码像素数量不完整')
    read = index => Number(raw[index])
  }
  const slope = frameNumber(ds, request.frame, 'x00289145', 'x00281053') ?? 1, intercept = frameNumber(ds, request.frame, 'x00289145', 'x00281052') ?? 0
  const pixels = new Float32Array(count), shift = native ? high + 1 - stored : 0, range = 2 ** stored
  for (let index = 0; index < count; index++) {
    let value = read(index)
    if (!float && bits > 1) { value = (value >>> shift) & (stored === 32 ? 0xffffffff : range - 1); if (stored === 32 && !signed) value >>>= 0; else if (signed && value >= range / 2) value -= range }
    pixels[index] = value * slope + intercept
    if (!Number.isFinite(pixels[index])) throw new Error('DICOM 含无效像素数值')
  }
  return { pixels, columns, rows, windowCenter: frameNumber(ds, request.frame, 'x00289132', 'x00281050'), windowWidth: frameNumber(ds, request.frame, 'x00289132', 'x00281051') }
}
