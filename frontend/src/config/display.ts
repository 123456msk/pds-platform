declare global {
  interface Window {
    __PDS_CONFIG__?: { showDemoHints?: boolean }
  }
}

export const SHOW_DEMO_HINTS = window.__PDS_CONFIG__?.showDemoHints !== false
