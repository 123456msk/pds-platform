import type { CodecModule } from './dicomWasmTypes'

type Codec = 'jpeg' | 'jls' | 'j2k' | 'htj2k' | 'jxl'
const modules = new Map<Codec, Promise<CodecModule>>()
async function wasm(codec: Codec) {
  let promise = modules.get(codec)
  if (!promise) {
    promise = (async () => {
      let factory: (options: { locateFile: (name: string) => string }) => Promise<CodecModule>, url: URL
      if (codec === 'jpeg') {
        factory = (await import('@cornerstonejs/codec-libjpeg-turbo-8bit/decodewasmjs')).default
        url = new URL('@cornerstonejs/codec-libjpeg-turbo-8bit/decodewasm', import.meta.url)
      } else if (codec === 'jls') {
        factory = (await import('@cornerstonejs/codec-charls/decodewasmjs')).default
        url = new URL('@cornerstonejs/codec-charls/decodewasm', import.meta.url)
      } else if (codec === 'j2k') {
        factory = (await import('@cornerstonejs/codec-openjpeg/decodewasmjs')).default
        url = new URL('@cornerstonejs/codec-openjpeg/decodewasm', import.meta.url)
      } else if (codec === 'htj2k') {
        factory = (await import('@cornerstonejs/codec-openjph/wasmjs')).default
        url = new URL('@cornerstonejs/codec-openjph/wasm', import.meta.url)
      } else {
        factory = (await import('@cornerstonejs/codec-libjxl/decodewasmjs')).default
        url = new URL('@cornerstonejs/codec-libjxl/decodewasm', import.meta.url)
      }
      return factory({ locateFile: name => name.endsWith('.wasm') ? url.href : name })
    })()
    modules.set(codec, promise)
    promise.catch(() => modules.delete(codec))
  }
  return promise
}

export async function decodeCompressed(data: Uint8Array, syntax: string, columns: number, rows: number, bits: number, signed: boolean): Promise<ArrayLike<number>> {
  const code = syntax.split('.').pop()
  if (['51', '53', '55'].includes(code!)) {
    const { default: JpegImage } = await import('./vendor/jpeg12.js')
    const jpeg = new JpegImage(); jpeg.parse(data); jpeg.colorTransform = false
    if (jpeg.width !== columns || jpeg.height !== rows) throw new Error('JPEG 尺寸与 DICOM 文件头不一致')
    return bits <= 8 ? jpeg.getData(columns, rows) : jpeg.getData16(columns, rows)
  }
  if (['57', '70'].includes(code!)) {
    const { Decoder } = await import('@cornerstonejs/jpeg-lossless-decoder-js')
    const decoder = new Decoder(), bytes = bits <= 8 ? 1 : 2
    const decoded = decoder.decode(data.buffer as ArrayBuffer, data.byteOffset, data.byteLength, bytes)
    if (decoder.frame.dimX !== columns || decoder.frame.dimY !== rows || decoder.frame.numComp !== 1) throw new Error('JPEG Lossless 尺寸与 DICOM 文件头不一致')
    const view = new DataView(decoded.buffer, decoded.byteOffset, decoded.byteLength)
    return bytes === 1 ? new Uint8Array(decoded.buffer, decoded.byteOffset, decoded.byteLength) :
      Uint16Array.from({ length: decoded.byteLength / 2 }, (_, index) => view.getUint16(index * 2, true))
  }
  const codec: Codec | undefined = code === '50' ? 'jpeg' : ['80', '81'].includes(code!) ? 'jls' : ['90', '91'].includes(code!) ? 'j2k' :
    ['96', '201', '202', '203'].includes(code!) ? 'htj2k' : ['110', '111', '112'].includes(code!) ? 'jxl' : undefined
  if (!codec) throw new Error(`不支持的 DICOM 压缩传输语法 ${syntax}`)
  const module = await wasm(codec)
  const Constructor = codec === 'jpeg' ? module.JPEGDecoder : codec === 'jls' ? module.JpegLSDecoder : codec === 'j2k' ? module.J2KDecoder : codec === 'htj2k' ? module.HTJ2KDecoder : module.JpegXLDecoder
  const decoder = new Constructor()
  try {
    decoder.getEncodedBuffer(data.length).set(data)
    if (codec === 'htj2k') decoder.decodeSubResolution!(0)
    else decoder.decode()
    const frame = decoder.getFrameInfo()
    if (frame.width !== columns || frame.height !== rows || frame.componentCount !== 1 || frame.bitsPerSample > 16) throw new Error('压缩像素尺寸或类型与 DICOM 文件头不一致')
    const raw = decoder.getDecodedBuffer(), copy = raw.slice(), view = new DataView(copy.buffer)
    if (frame.bitsPerSample <= 8) return signed ? new Int8Array(copy.buffer) : copy
    const isSigned = frame.isSigned ?? signed
    return isSigned ? Int16Array.from({ length: copy.byteLength / 2 }, (_, index) => view.getInt16(index * 2, true)) :
      Uint16Array.from({ length: copy.byteLength / 2 }, (_, index) => view.getUint16(index * 2, true))
  } catch (error) {
    throw new Error(typeof error === 'number' && module.getExceptionMessage ? module.getExceptionMessage(error) : error instanceof Error ? error.message : String(error))
  } finally { decoder.delete() }
}
