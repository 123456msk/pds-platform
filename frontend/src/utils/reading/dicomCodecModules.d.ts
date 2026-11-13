declare module '@cornerstonejs/codec-*/decodewasmjs' {
  const factory: (options: { locateFile: (name: string) => string }) => Promise<import('./dicomWasmTypes').CodecModule>
  export default factory
}
declare module '@cornerstonejs/codec-openjph/wasmjs' {
  const factory: (options: { locateFile: (name: string) => string }) => Promise<import('./dicomWasmTypes').CodecModule>
  export default factory
}
declare module 'pako' {
  export class Inflate {
    constructor(options: { raw: boolean; chunkSize: number })
    onData: (chunk: Uint8Array) => void
    err: number
    msg: string
    push(data: Uint8Array, final: boolean): boolean
  }
}
