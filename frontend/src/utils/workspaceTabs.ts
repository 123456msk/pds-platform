export type WorkspaceResource = {
  key: 'home' | 'cases' | 'reading' | 'account' | 'administration'
  path: string
}

/** Record details use their own tabs; these names belong only to stable top-level workspaces. */
export function workspaceResource(path: string): WorkspaceResource | null {
  const url = new URL(path, window.location.origin)
  if (url.origin !== window.location.origin) return null
  const pathname = url.pathname.replace(/\/$/, '')
  const key = pathname === '' || pathname === '/statistics' ? 'home' : pathname === '/patients' ? 'cases'
    : pathname === '/reading' && !url.searchParams.has('examinationId') ? 'reading'
      : pathname === '/account' ? 'account'
        : pathname === '/admin' || pathname === '/admin/storage' ? 'administration' : null
  return key ? { key, path: url.pathname + url.search + url.hash } : null
}

export const workspaceTabName = (resource: Pick<WorkspaceResource, 'key'>) => `pds-workspace-${resource.key}`
export const OPEN_WORKSPACE_EVENT = 'pds:open-workspace'

/** Call synchronously from a click. A blocked popup must never navigate the source page. */
export function openWorkspacePage(path: string): boolean {
  const resource = workspaceResource(path)
  if (!resource) return false
  const target = window.open('', workspaceTabName(resource))
  if (!target) return false
  try {
    if (target.location.href === 'about:blank') target.location.replace(resource.path)
    else {
      if (target.location.origin !== window.location.origin || workspaceResource(target.location.href)?.key !== resource.key) return false
      if (resource.key === 'reading') {
        const returnTo = new URL(resource.path, window.location.origin).searchParams.get('returnTo')
        if (returnTo) target.dispatchEvent(new CustomEvent('pds:reading-entry', { detail: { returnTo } }))
      }
      // Reopening cases or external reading preserves its filters, files, frame and mask draft.
      // Administration's child pages share one tab and navigate through its SPA leave guards.
      if (resource.key === 'administration' && target.location.pathname + target.location.search + target.location.hash !== resource.path) {
        target.dispatchEvent(new CustomEvent(OPEN_WORKSPACE_EVENT, { detail: resource.path }))
      }
    }
    target.focus()
    return true
  } catch { return false }
}

/** Release a stale name when its page moves into a record, login, or another workspace. */
export function registerWorkspaceTab(path: string): void {
  const resource = workspaceResource(path)
  if (window.name.startsWith('pds-workspace-') && window.name !== (resource ? workspaceTabName(resource) : '')) window.name = ''
  if (resource) window.name = workspaceTabName(resource)
}

export function releaseWorkspaceTab(): void {
  if (window.name.startsWith('pds-workspace-')) window.name = ''
}
