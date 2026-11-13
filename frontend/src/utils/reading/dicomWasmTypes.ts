export interface CodecFrame { width: number; height: number; bitsPerSample: number; componentCount: number; isSigned?: boolean }
export interface CodecDecoder {
  getEncodedBuffer(length: number): Uint8Array
  decode(): void
  decodeSubResolution?(level: number): void
  getFrameInfo(): CodecFrame
  getDecodedBuffer(): Uint8Array
  delete(): void
}
export interface CodecModule {
  JPEGDecoder: new () => CodecDecoder
  JpegLSDecoder: new () => CodecDecoder
  J2KDecoder: new () => CodecDecoder
  HTJ2KDecoder: new () => CodecDecoder
  JpegXLDecoder: new () => CodecDecoder
  getExceptionMessage?(error: number): string
}
