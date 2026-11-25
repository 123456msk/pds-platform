export type DetailResource = {
  kind: 'patient' | 'examination'
  id: number
  patientId?: number
  key: string
  path: string
}

/** Identify the patient or examination whose edit lock belongs to this page. */
export function detailResource(path: string): DetailResource | null {
  const url = new URL(path, window.location.origin)
  if (url.origin !== window.location.origin) return null
  const exam = url.pathname.match(/^\/patients\/(\d+)\/examinations\/(\d+)(?:\/|$)/)
  if (exam) return { kind: 'examination', id: Number(exam[2]), patientId: Number(exam[1]), key: `examination:${Number(exam[2])}`, path: url.pathname + url.search + url.hash }
  const patient = url.pathname.match(/^\/patients\/(\d+)\/?$/)
  if (patient) return { kind: 'patient', id: Number(patient[1]), key: `patient:${Number(patient[1])}`, path: url.pathname + url.search + url.hash }
  const legacyExam = Number(url.searchParams.get('examinationId'))
  if (url.pathname === '/reading' && Number.isSafeInteger(legacyExam) && legacyExam > 0) return { kind: 'examination', id: legacyExam, key: `examination:${legacyExam}`, path: url.pathname + url.search + url.hash }
  return null
}

export const detailTabName = (resource: Pick<DetailResource, 'key'>) => `pds-detail-${resource.key.replace(':', '-')}`
