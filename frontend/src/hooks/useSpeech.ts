import { useCallback, useEffect, useRef, useState } from 'react'
import { api, errorText } from '../api/client'

export type SpeechState = 'idle' | 'loading' | 'playing'

/**
 * Reads a message aloud. The backend splits it into sentence-sized chunks (code blocks, tables
 * and URLs dropped) and synthesises one at a time, so playback starts on the first chunk while
 * the rest are still being generated. The next chunk is fetched while the current one plays.
 */
export function useSpeech() {
  const [state, setState] = useState<SpeechState>('idle')
  const [speakingId, setSpeakingId] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  // Bumped whenever playback ends or is replaced, so an older run's fetches are discarded.
  const session = useRef(0)
  const audio = useRef<HTMLAudioElement | null>(null)
  const urls = useRef<string[]>([])

  const release = useCallback(() => {
    audio.current?.pause()
    audio.current = null
    for (const url of urls.current) URL.revokeObjectURL(url)
    urls.current = []
  }, [])

  const stop = useCallback(() => {
    session.current += 1
    release()
    setState('idle')
    setSpeakingId(null)
  }, [release])

  useEffect(() => stop, [stop])

  const speak = useCallback(
    async (id: string, text: string) => {
      if (speakingId === id && state !== 'idle') {
        stop()
        return
      }
      stop()
      const mine = session.current
      const live = () => session.current === mine
      setError(null)
      setState('loading')
      setSpeakingId(id)
      try {
        const { segments } = await api.planSpeech(text)
        if (!live()) return
        if (!segments.length) {
          stop()
          setError('Nothing to read aloud in that message.')
          return
        }
        // Keep one chunk in flight ahead of the one playing.
        let next: Promise<Blob> = api.speak(segments[0])
        for (let i = 0; i < segments.length && live(); i++) {
          const blob = await next
          if (!live()) return
          if (i + 1 < segments.length) next = api.speak(segments[i + 1])
          const url = URL.createObjectURL(blob)
          urls.current.push(url)
          const el = new Audio(url)
          audio.current = el
          setState('playing')
          await new Promise<void>((resolve, reject) => {
            el.onended = () => resolve()
            el.onerror = () => reject(new Error('The browser could not play the audio.'))
            el.play().catch(reject)
          })
          URL.revokeObjectURL(url)
          urls.current = urls.current.filter((u) => u !== url)
        }
        if (live()) stop()
      } catch (err) {
        // A run replaced by a newer one rejects its in-flight fetch; that is not an error.
        if (!live()) return
        stop()
        setError(errorText(err))
      }
    },
    [speakingId, state, stop],
  )

  return { state, speakingId, error, clearError: () => setError(null), speak, stop }
}
