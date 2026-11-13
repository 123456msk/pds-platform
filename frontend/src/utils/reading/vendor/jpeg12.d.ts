export default class JpegImage {
  width: number
  height: number
  colorTransform: boolean
  parse(data: Uint8Array): void
  getData(width: number, height: number): Uint8Array
  getData16(width: number, height: number): Uint16Array
}
