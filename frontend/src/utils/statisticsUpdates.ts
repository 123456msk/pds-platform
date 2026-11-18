const key = 'pds:statistics-updated'

export function notifyStatisticsUpdated() {
  window.dispatchEvent(new Event(key))
  try { localStorage.setItem(key, `${Date.now()}-${Math.random()}`) } catch { /* Focus refresh remains available. */ }
}

export function subscribeStatisticsUpdates(refresh: () => void) {
  const onStorage = (event: StorageEvent) => { if (event.key === key) refresh() }
  window.addEventListener(key, refresh)
  window.addEventListener('storage', onStorage)
  return () => {
    window.removeEventListener(key, refresh)
    window.removeEventListener('storage', onStorage)
  }
}
