import { useCallback, useEffect, useRef, useState } from 'react'
import { wsUrl } from '../api/client'

export type DictationState = 'idle' | 'starting' | 'recording' | 'finishing'

export interface DictationResult {
  text: string
  partial: string
  context: string
  pcm: Uint8Array
}

interface StartOptions {
  threadId?: string | null
  /** Replaces the context built from the thread. */
  context?: string
  language?: string | null
  onText?: (text: string) => void
  onDone?: (result: DictationResult) => void
}

// Runs on the audio thread: averages the mic's native rate down to 16 kHz mono s16 and posts
// 100 ms blocks. (A 16 kHz AudioContext would do this for us, but Firefox rejects mic input there.)
const WORKLET = `
class Pcm16k extends AudioWorkletProcessor {
  constructor() { super(); this.ratio = sampleRate / 16000; this.acc = 0; this.weight = 0; this.out = new Int16Array(1600); this.n = 0
    this.port.onmessage = () => { this.emit(); this.port.postMessage('flushed') } }
  emit() { if (this.n) { const b = this.out.slice(0, this.n); this.port.postMessage(b.buffer, [b.buffer]); this.n = 0 } }
  push(v) { this.out[this.n++] = Math.max(-1, Math.min(1, v)) * 32767; if (this.n === this.out.length) this.emit() }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0]
    if (ch) for (let i = 0; i < ch.length; i++) {
      let left = 1
      while (this.weight + left >= this.ratio - 1e-9) {
        const part = this.ratio - this.weight
        this.push((this.acc + ch[i] * part) / this.ratio)
        left -= part; this.acc = 0; this.weight = 0
        if (left < 1e-9) { left = 0; break }
      }
      this.acc += ch[i] * left; this.weight += left
    }
    return true
  }
}
registerProcessor('pcm16k', Pcm16k)
`

/** Stop by itself after this long with nothing being said. */
const SILENCE_STOP_MS = 10_000
/**
 * Peak level that counts as speech, as a fraction of full scale. The browser's automatic gain
 * control lifts room noise, so this sits well above it; quiet speech still clears it easily.
 */
const SPEECH_PEAK = 0.02

function micError(err: unknown): string {
  const name = err instanceof DOMException ? err.name : ''
  if (name === 'NotAllowedError') return 'Microphone access is blocked for this site in the browser.'
  if (name === 'NotFoundError') return 'No microphone found.'
  return err instanceof Error ? err.message : String(err)
}

export function useDictation() {
  const [state, setState] = useState<DictationState>('idle')
  const [modelReady, setModelReady] = useState(false)
  const [level, setLevel] = useState(0)
  const [error, setError] = useState<string | null>(null)
  // Bumped whenever a session ends, so callbacks of an older session are ignored.
  const session = useRef(0)
  const teardown = useRef<(() => void) | null>(null)
  const requestStop = useRef<(() => void) | null>(null)

  const cancel = useCallback(() => {
    session.current += 1
    teardown.current?.()
    teardown.current = null
    requestStop.current = null
    setLevel(0)
    setState('idle')
  }, [])

  useEffect(() => cancel, [cancel])

  const start = useCallback(
    async (opts: StartOptions) => {
      cancel()
      const id = session.current
      const live = () => session.current === id
      setError(null)
      setModelReady(false)
      if (!navigator.mediaDevices?.getUserMedia) {
        setError('The microphone needs HTTPS: open the dashboard through its Tailscale address.')
        return
      }
      setState('starting')
      let stream: MediaStream | null = null
      let audio: AudioContext | null = null
      let ws: WebSocket | null = null
      const stopAudio = () => {
        stream?.getTracks().forEach((t) => t.stop())
        if (audio && audio.state !== 'closed') void audio.close()
      }
      teardown.current = () => {
        stopAudio()
        ws?.close()
      }
      try {
        // Create the context before the first await: Safari needs the click gesture for it.
        audio = new AudioContext()
        void audio.resume()
        stream = await navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
        })
        const url = URL.createObjectURL(new Blob([WORKLET], { type: 'text/javascript' }))
        try {
          await audio.audioWorklet.addModule(url)
        } finally {
          URL.revokeObjectURL(url)
        }
        if (!live()) {
          stopAudio()
          return
        }
      } catch (err) {
        stopAudio()
        if (live()) {
          cancel()
          setError(micError(err))
        }
        return
      }

      const blocks: Uint8Array[] = []
      let sent = 0
      let stopped = false
      let partial = ''
      let context = ''
      let lastVoice = performance.now()
      const flush = () => {
        if (ws?.readyState !== WebSocket.OPEN) return
        while (sent < blocks.length) ws.send(blocks[sent++] as Uint8Array<ArrayBuffer>)
        if (stopped) ws.send(JSON.stringify({ type: 'stop' }))
      }
      const fail = (message: string) => {
        if (!live()) return
        cancel()
        setError(message)
      }

      const node = new AudioWorkletNode(audio, 'pcm16k', { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1 })
      node.port.onmessage = (e: MessageEvent<ArrayBuffer | 'flushed'>) => {
        if (!live() || stopped) return
        if (e.data === 'flushed') {
          stopped = true
          stopAudio()
          flush()
          return
        }
        const buf = e.data as ArrayBuffer
        blocks.push(new Uint8Array(buf))
        const pcm = new Int16Array(buf)
        let peak = 0
        for (const v of pcm) peak = Math.max(peak, Math.abs(v))
        const level = peak / 32768
        if (level > SPEECH_PEAK) lastVoice = performance.now()
        setLevel(level)
        flush()
      }
      audio.createMediaStreamSource(stream).connect(node)
      node.connect(audio.destination) // silent output: keeps the node pulled in Safari

      requestStop.current = () => {
        setState('finishing')
        setLevel(0)
        node.port.postMessage('flush')
      }

      // Nothing said for SILENCE_STOP_MS: finish the dictation rather than hold the microphone
      // and the speech model open. Both the level and the transcript count as being said
      // something, so a model that is still loading cannot cut a sentence short.
      const watchdog = setInterval(() => {
        if (!live() || stopped) return
        if (performance.now() - lastVoice > SILENCE_STOP_MS) requestStop.current?.()
      }, 1000)
      const stopWatchdog = () => clearInterval(watchdog)
      const releaseAudio = teardown.current
      teardown.current = () => {
        stopWatchdog()
        releaseAudio?.()
      }

      ws = new WebSocket(wsUrl('/ws/voice'))
      ws.onopen = () => {
        ws?.send(JSON.stringify({ thread_id: opts.threadId ?? null, context: opts.context, language: opts.language ?? null }))
        flush()
      }
      ws.onmessage = (e) => {
        if (!live()) return
        const msg = JSON.parse(e.data as string)
        if (msg.type === 'context') context = msg.text
        else if (msg.type === 'ready') setModelReady(true)
        else if (msg.type === 'partial') {
          if (msg.text !== partial) lastVoice = performance.now()
          partial = msg.text
          opts.onText?.(partial)
        } else if (msg.type === 'error') fail(msg.message)
        else if (msg.type === 'final') {
          const pcm = new Uint8Array(blocks.reduce((n, b) => n + b.length, 0))
          let at = 0
          for (const b of blocks) {
            pcm.set(b, at)
            at += b.length
          }
          stopWatchdog()
          cancel()
          opts.onText?.(msg.text)
          opts.onDone?.({ text: msg.text, partial, context, pcm })
        }
      }
      ws.onclose = () => fail('The speech connection closed before the transcript was ready.')
      setState('recording')
    },
    [cancel],
  )

  const stop = useCallback(() => requestStop.current?.(), [])

  return { state, modelReady, level, error, clearError: () => setError(null), start, stop, cancel }
}
