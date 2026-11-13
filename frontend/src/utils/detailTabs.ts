export type DetailResource = {
  kind: 'patient' | 'examination'
  id: number
  patientId?: number
  key: string
  path: string
}

/** A patient and each examination have their own reusable browser tab. */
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
export const OPEN_DETAIL_EVENT = 'pds:open-detail'

export function openDetailPage(path: string, navigateExisting = false): boolean {
  const resource = detailResource(path)
  if (!resource) return false
  // Opening an empty named target returns the existing window without navigating it.
  // Repeated clicks must not reload an analysis step or destroy a mask draft.
  const target = window.open('', detailTabName(resource))
  if (!target) return false
  try {
    if (target.location.href === 'about:blank') target.location.replace(resource.path)
    else if (target.location.origin === window.location.origin && (detailResource(target.location.href)?.key !== resource.key || (navigateExisting && target.location.pathname + target.location.search + target.location.hash !== resource.path))) {
      // A background upload may still own this window's name after route changes.
      // Navigate through its SPA router so active requests and leave guards survive.
      target.dispatchEvent(new CustomEvent(OPEN_DETAIL_EVENT, { detail: resource.path }))
    }
    target.focus()
    return true
  } catch {
    // A target navigated outside this platform must not be repurposed silently.
    return false
  }
}

export const openPatientPage = (patientId: number) => openDetailPage(`/patients/${patientId}`)
export const openExaminationPage = (patientId: number, examinationId: number, suffix = '') =>
  openDetailPage(`/patients/${patientId}/examinations/${examinationId}${suffix ? `/${suffix.replace(/^\//, '')}` : ''}`, Boolean(suffix))
