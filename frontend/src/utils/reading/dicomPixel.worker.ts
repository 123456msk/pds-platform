import { decodeDicomPixelRequest } from './dicomPixelDecoder'
import type { DicomPixelRequest, DicomPixelResponse } from './dicomPixelTypes'

self.onmessage = async (event: MessageEvent<DicomPixelRequest>) => {
  const request = event.data
  try { const result = await decodeDicomPixelRequest(request); self.postMessage({ id: request.id, result } satisfies DicomPixelResponse, { transfer: [result.pixels.buffer] }) }
  catch (error) { self.postMessage({ id: request.id, error: error instanceof Error ? error.message : String(error) } satisfies DicomPixelResponse) }
}
