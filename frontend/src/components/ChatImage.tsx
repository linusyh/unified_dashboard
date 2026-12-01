import { ExternalLink, FolderOpen, ImageOff, Image as ImageIcon, X } from 'lucide-react'
import { createContext, useContext, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { api, errorText } from '../api/client'
import { localImagePath } from '../utils/images'
import { openPathInFiles } from '../utils/openPath'

/** Folder that relative image paths in a message are resolved against (the thread's workspace). */
export const ImageBaseContext = createContext<string | null>(null)

function Lightbox({ src, alt, path, onClose }: { src: string; alt: string; path: string | null; onClose: () => void }) {
  const [actual, setActual] = useState(false)
  const dialogRef = useRef<HTMLDivElement>(null)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  useEffect(() => {
    const before = document.activeElement as HTMLElement | null
    dialogRef.current?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        e.stopPropagation()
        onCloseRef.current()
      } else if (e.key === 'Tab') {
        // Keep focus inside: cycle through the toolbar.
        const items = Array.from(dialogRef.current?.querySelectorAll<HTMLElement>('a[href],button') ?? [])
        if (items.length === 0) return
        e.preventDefault()
        const at = items.indexOf(document.activeElement as HTMLElement)
        items[(at + (e.shiftKey ? -1 : 1) + items.length) % items.length].focus()
      }
    }
    document.addEventListener('keydown', onKey, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      before?.focus?.({ preventScroll: true })
    }
  }, [])
  const tool = 'grid size-11 place-items-center rounded-lg bg-slate-900/90 border border-slate-700 text-slate-200 hover:bg-slate-800'
  return createPortal(
    <div
      ref={dialogRef}
      tabIndex={-1}
      role="dialog"
      aria-modal="true"
      aria-label={alt || 'Image'}
      className="fixed inset-0 z-[100] flex flex-col bg-black/90 outline-none"
      // React events bubble to the message (and any link around the image): keep them here.
      onClick={(e) => {
        e.stopPropagation()
        onClose()
      }}
    >
      <div
        className="flex shrink-0 items-center gap-2 px-3 pb-2 pt-[max(0.5rem,env(safe-area-inset-top))]"
        onClick={(e) => e.stopPropagation()}
      >
        <span className="min-w-0 flex-1 truncate font-mono text-xs text-slate-300">{path ?? alt}</span>
        {path && (
          <button
            type="button"
            className={tool}
            aria-label="Show in Files"
            title="Show in Files"
            onClick={() => {
              onClose()
              openPathInFiles(path)
            }}
          >
            <FolderOpen className="size-4" />
          </button>
        )}
        <a className={tool} href={src} target="_blank" rel="noreferrer" aria-label="Open in a new tab" title="Open in a new tab">
          <ExternalLink className="size-4" />
        </a>
        <button type="button" className={tool} aria-label="Close image" title="Close" onClick={onClose}>
          <X className="size-4" />
        </button>
      </div>
      <div className="flex min-h-0 flex-1 overflow-auto p-2">
        <img
          src={src}
          alt={alt}
          onClick={(e) => {
            e.stopPropagation()
            setActual((v) => !v)
          }}
          title={actual ? 'Fit to screen' : 'Actual size'}
          className={`m-auto ${actual ? 'max-w-none cursor-zoom-out' : 'max-h-full max-w-full cursor-zoom-in object-contain'}`}
        />
      </div>
    </div>,
    document.body,
  )
}

/** A fixed-height thumbnail (so loading never moves the transcript); tap for full size. */
export function ImageThumb({
  src,
  path,
  alt,
  small,
  linked,
}: {
  src: string
  path: string | null
  alt: string
  small?: boolean
  /** Shown under a link that already names the file. */
  linked?: boolean
}) {
  const [open, setOpen] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const explain = () => {
    if (!path) {
      setError("Image didn't load")
      return
    }
    // The <img> error has no reason; the endpoint's JSON does (missing, blocked, …).
    setError('Image unavailable')
    const ctl = new AbortController()
    fetch(src, { signal: ctl.signal })
      .then(async (r) => {
        if (r.ok) {
          setError('Not a readable image')
          ctl.abort()
          return
        }
        const why = errorText(new Error(await r.text()))
        setError(/^Not (found|a file)\b/.test(why) ? 'File not found' : why.replace(/\.$/, ''))
      })
      .catch(() => {})
  }

  if (error)
    return (
      <span className="my-1 inline-flex max-w-full items-center gap-1.5 rounded-md border border-slate-800 bg-slate-950/60 px-2 py-1 text-[11px] text-slate-400">
        <ImageOff className="h-3.5 w-3.5 shrink-0" />
        <span className="min-w-0 break-all">
          {error}
          {!linked && (path || alt) ? `: ${path ?? alt}` : ''}
        </span>
      </span>
    )
  return (
    <>
      <button
        type="button"
        onClick={(e) => {
          e.preventDefault()
          e.stopPropagation()
          setOpen(true)
        }}
        aria-label={`Open image ${alt || path || ''}`.trim()}
        title={path ?? alt}
        className={`my-1 inline-block max-w-full cursor-zoom-in overflow-hidden rounded-lg border border-slate-800 bg-slate-950/60 align-top hover:border-slate-600 focus-visible:outline-2 focus-visible:outline-cyan-500 ${
          small ? 'h-40 min-w-24' : 'h-56 min-w-32'
        }`}
      >
        <img src={src} alt={alt} loading="lazy" decoding="async" onError={explain} className="mx-auto h-full max-w-full object-contain" />
      </button>
      {open && <Lightbox src={src} alt={alt} path={path} onClose={() => setOpen(false)} />}
    </>
  )
}

export function LocalImage({ path, alt, small, linked }: { path: string; alt?: string; small?: boolean; linked?: boolean }) {
  return (
    <ImageThumb
      key={path}
      src={api.fileDownloadUrl(path, true)}
      path={path}
      alt={alt || path.split('/').pop() || 'image'}
      small={small}
      linked={linked}
    />
  )
}

/** `![alt](src)` in a message: local paths go through the file endpoint, remote ones load on tap. */
export function MarkdownImage({ src, alt = '' }: { src?: string; alt?: string }) {
  const base = useContext(ImageBaseContext)
  const [allowed, setAllowed] = useState<string | null>(null)
  if (!src) return <span className="text-slate-400">{alt || '[image]'}</span>
  if (src.startsWith('data:')) return <ImageThumb key={src} src={src} path={null} alt={alt} />
  const path = localImagePath(src, base)
  if (path) return <LocalImage path={path} alt={alt} />
  if (!/^https?:/i.test(src))
    return (
      <span className="font-mono text-xs text-slate-400">
        {alt ? `${alt} (${src})` : src}
      </span>
    )
  if (allowed === src) return <ImageThumb key={src} src={src} path={null} alt={alt} />
  let host = src
  try {
    host = new URL(src).host
  } catch {
    // shown as written
  }
  return (
    <button
      type="button"
      onClick={(e) => {
        e.preventDefault()
        e.stopPropagation()
        setAllowed(src)
      }}
      title={src}
      className="my-1 inline-flex max-w-full items-center gap-2 rounded-lg border border-dashed border-slate-700 bg-slate-950/60 px-3 py-2 text-xs text-slate-300 hover:bg-slate-900"
    >
      <ImageIcon className="h-4 w-4 shrink-0 text-cyan-400" />
      <span className="truncate">
        Load image from {host}
        {alt ? ` · ${alt}` : ''}
      </span>
    </button>
  )
}
