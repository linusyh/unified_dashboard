/**
 * "Open this path in the Files tab", from anywhere (e.g. a file:// link in a chat message).
 * App listens for the event, switches to Files, and hands the path to FilesView.
 */
export const OPEN_PATH_EVENT = 'aod:open-path'

export function openPathInFiles(path: string): void {
  window.dispatchEvent(new CustomEvent<string>(OPEN_PATH_EVENT, { detail: path }))
}

/** The local path of a file:// URL (line anchors like #L12 dropped), else null. */
export function fileUrlPath(href: string | undefined | null): string | null {
  if (!href || !href.toLowerCase().startsWith('file://')) return null
  try {
    const url = new URL(href)
    const path = decodeURIComponent(url.pathname)
    return path.startsWith('/') ? path : null
  } catch {
    return null
  }
}
