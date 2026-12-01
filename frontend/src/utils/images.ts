import { fileUrlPath } from './openPath'

const IMAGE_PATH_RE = /\.(png|jpe?g|gif|webp|avif|bmp|ico|svg)$/i

export function isImagePath(path: string): boolean {
  return IMAGE_PATH_RE.test(path)
}

/** The path on the dashboard's machine an image URL points at, or null (remote or unresolvable). */
export function localImagePath(src: string, workspace?: string | null): string | null {
  const fromFileUrl = fileUrlPath(src)
  if (fromFileUrl) return fromFileUrl
  if (/^[a-z][a-z0-9+.-]*:/i.test(src) || src.startsWith('//')) return null
  let path = src
  try {
    path = decodeURIComponent(src)
  } catch {
    // a literal % in the name: use it as written
  }
  if (path.startsWith('/') || path.startsWith('~/')) return path
  return workspace ? `${workspace.replace(/\/$/, '')}/${path}` : null
}

const SEND_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp']
/** For the file picker. Naming JPEG and not HEIC makes iOS convert photos to JPEG itself. */
export const IMAGE_ACCEPT = SEND_TYPES.join(',')
export const MAX_CHAT_IMAGES = 10
const MAX_BYTES = 4 * 1024 * 1024
const MAX_EDGE = 3000

/** Image files in a paste or drop. */
export function imageFiles(data: DataTransfer): File[] {
  return Array.from(data.files).filter((f) => f.type.startsWith('image/') || /\.(heic|heif)$/i.test(f.name))
}

/** A file the server accepts: other formats (HEIC…) and very large pictures become JPEG. */
export async function prepareImage(file: File): Promise<Blob> {
  const sendable = SEND_TYPES.includes(file.type)
  if (sendable && (file.size <= MAX_BYTES || file.type === 'image/gif')) return file
  const url = URL.createObjectURL(file)
  try {
    const img = new Image()
    img.src = url
    await img.decode()
    const scale = Math.min(1, MAX_EDGE / Math.max(img.naturalWidth, img.naturalHeight))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale))
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new Error('no canvas')
    ctx.fillStyle = '#fff'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.drawImage(img, 0, 0, canvas.width, canvas.height)
    const blob = await new Promise<Blob | null>((done) => canvas.toBlob(done, 'image/jpeg', 0.9))
    if (!blob) throw new Error('no blob')
    return blob
  } catch {
    if (sendable) return file
    throw new Error(`This browser can't read ${file.name || 'that image'}. Use PNG, JPEG, GIF or WebP.`)
  } finally {
    URL.revokeObjectURL(url)
  }
}
