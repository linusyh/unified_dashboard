import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errorText } from '../api/client'
import type { TtsOpts } from '../types/api'

export type SpeechState = 'idle' | 'loading' | 'playing'

/** How much synthesised audio may be queued ahead of the speaker, in seconds. */
const LOOKAHEAD = 6

export interface SpeechTiming {
  /** Milliseconds from the click to the first sound. The number worth tuning for. */
  firstSoundMs: number
  segments: number
}

/**
 * Reads text aloud, starting on the first chunk.
 *
 * The backend splits the text into chunks - code blocks, tables and URLs dropped - with a short
 * lead so the first one is quick. Each is synthesised in turn and scheduled on a Web Audio clock
 * rather than played through an `<audio>` element, which is what keeps the joins silent: a
 * buffer is queued to start at the exact moment the previous one ends.
 *
 * Synthesis never runs more than LOOKAHEAD seconds of audio ahead of the speaker, so stopping
 * after one sentence wastes at most that much work. Stopping also aborts the request in flight.
 */
export function useSpeech() {
  const [state, setState] = useState<SpeechState>('idle')
  const [speakingId, setSpeakingId] = useState<string | null>(null)
  const [timing, setTiming] = useState<SpeechTiming | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Bumped whenever playback ends or is replaced, so an older run's work is discarded.
  const session = useRef(0)
  const ctx = useRef<AudioContext | null>(null)
  const sources = useRef<AudioBufferSourceNode[]>([])
  const abort = useRef<AbortController | null>(null)

  const release = useCallback(() => {
    abort.current?.abort()
    abort.current = null
    for (const src of sources.current) {
      src.onended = null
      try {
        src.stop()
      } catch {
        // Already finished; stopping a stopped source throws in some browsers.
      }
    }
    sources.current = []
  }, [])

  const stop = useCallback(() => {
    session.current += 1
    release()
    setState('idle')
    setSpeakingId(null)
  }, [release])

  useEffect(() => {
    const close = () => {
      void ctx.current?.close()
      ctx.current = null
    }
    return () => {
      stop()
      close()
    }
  }, [stop])

  const speak = useCallback(
    async (id: string, text: string, options?: { voice?: string; opts?: TtsOpts }) => {
      if (speakingId === id && state !== 'idle') {
        stop()
        return
      }
      stop()
      const mine = session.current
      const live = () => session.current === mine
      setError(null)
      setTiming(null)
      setState('loading')
      setSpeakingId(id)
      const clickedAt = performance.now()
      try {
        if (!ctx.current || ctx.current.state === 'closed') ctx.current = new AudioContext()
        const audio = ctx.current
        // Autoplay policy suspends a context created outside a gesture; this call is inside one.
        if (audio.state === 'suspended') await audio.resume()

        const { segments } = await api.planSpeech(text)
        if (!live()) return
        if (!segments.length) {
          stop()
          setError('Nothing to read aloud in that message.')
          return
        }

        let cursor = 0 // when the next chunk should start, on the audio clock
        let last: AudioBufferSourceNode | null = null
        for (let i = 0; i < segments.length && live(); i++) {
          while (live() && cursor - audio.currentTime > LOOKAHEAD) {
            await new Promise((r) => setTimeout(r, 120))
          }
          if (!live()) return
          abort.current = new AbortController()
          const clip = await api.speak(segments[i], options?.voice, options?.opts, abort.current.signal)
          if (!live()) return
          const buffer = await audio.decodeAudioData(await clip.blob.arrayBuffer())
          if (!live()) return
          const src = audio.createBufferSource()
          src.buffer = buffer
          src.connect(audio.destination)
          // A small offset on the first chunk only: later ones butt against the previous end.
          const startAt = Math.max(audio.currentTime + 0.02, cursor)
          src.start(startAt)
          cursor = startAt + buffer.duration
          sources.current.push(src)
          last = src
          if (i === 0) {
            setState('playing')
            setTiming({ firstSoundMs: Math.round(performance.now() - clickedAt), segments: segments.length })
          }
        }
        const tail = last
        if (!live() || !tail) return
        await new Promise<void>((resolve) => {
          tail.onended = () => resolve()
        })
        if (live()) stop()
      } catch (err) {
        // A run replaced by a newer one aborts its request; that is not an error worth showing.
        if (!live() || (err instanceof DOMException && err.name === 'AbortError')) return
        stop()
        setError(errorText(err))
      }
    },
    [speakingId, state, stop],
  )

  return { state, speakingId, timing, error, clearError: () => setError(null), speak, stop }
}
