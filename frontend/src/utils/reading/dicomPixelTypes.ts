export interface DicomPixels {
  pixels: Float32Array
  columns: number
  rows: number
  windowCenter?: number
  windowWidth?: number
}
export interface DicomPixelRequest { id: number; source: string; file?: File; frame: number; syntax: string }
export interface DicomPixelResponse { id: number; result?: DicomPixels; error?: string }
