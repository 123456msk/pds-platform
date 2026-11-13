import { splitDoctorCsv } from './doctorCsv'
self.onmessage = (event: MessageEvent<string>) => {
  try { self.postMessage({ batches: splitDoctorCsv(event.data) }) }
  catch (error) { self.postMessage({ error: (error as Error).message }) }
}
