import { Loader2, Mic, Play, Save, Speaker, Square, Trash2 } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { api, errorText } from '../api/client'
import { useDictation, type DictationResult } from '../hooks/useDictation'
import { useSpeech } from '../hooks/useSpeech'
import type { ChatThread, TtsStatus, VoiceClip, VoiceContext, VoiceStatus } from '../types/api'

const CARD = 'rounded-xl bg-slate-900/75 border border-slate-800/80 p-4'
const FIELD =
  'w-full rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-base md:text-sm text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500'
const BUTTON =
  'inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-2 text-xs font-semibold text-slate-200 disabled:opacity-40'

const STATUS_TEXT: Record<VoiceStatus['status'], string> = {
  ready: 'Model loaded',
  loading: 'Loading model…',
  stopped: 'Model not loaded (starts when you record)',
  not_installed: 'Not installed: run scripts/install-voice.sh',
  error: 'Model failed to load',
}

const VARIANT_LABEL = { none: 'No context', terms: 'Terms only', summary: 'Summary only', both: 'Both' } as const

const TTS_ENGINES = [
  { id: 'qwen', label: 'Qwen3-TTS 0.6B (NVIDIA GPU)', note: 'Richer voices. ~2x faster than real time, needs ~2.6 GB of GPU memory.' },
  { id: 'kokoro', label: 'Kokoro-82M (CPU)', note: 'Plainer but ~15x faster than real time, and leaves both GPUs alone.' },
] as const

const SAMPLE_TEXT =
  'I restarted the FastAPI backend and all of the tests pass. Nothing has been committed yet.'

function toBase64(bytes: Uint8Array): string {
  let out = ''
  for (let i = 0; i < bytes.length; i += 0x8000) out += String.fromCharCode(...bytes.subarray(i, i + 0x8000))
  return btoa(out)
}

export function VoiceView({ threads, active = true }: { threads: ChatThread[]; active?: boolean }) {
  const dictation = useDictation()
  const [status, setStatus] = useState<VoiceStatus | null>(null)
  const [threadId, setThreadId] = useState('')
  const [context, setContext] = useState<VoiceContext>({ text: '', summary: '', terms: [] })
  const [live, setLive] = useState('')
  const [result, setResult] = useState<DictationResult | null>(null)
  const [reference, setReference] = useState('')
  const [clips, setClips] = useState<VoiceClip[]>([])
  const [glossary, setGlossary] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const speech = useSpeech()
  const [tts, setTts] = useState<TtsStatus | null>(null)
  const [sample, setSample] = useState(SAMPLE_TEXT)

  const guard = useCallback(async (key: string, fn: () => Promise<void>) => {
    setBusy(key)
    setError(null)
    try {
      await fn()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(null)
    }
  }, [])

  // The tab stays mounted when you switch away, so release the microphone and stop playback.
  const { cancel: cancelDictation } = dictation
  const stopSpeech = speech.stop
  useEffect(() => {
    if (active) return
    cancelDictation()
    stopSpeech()
  }, [active, cancelDictation, stopSpeech])

  useEffect(() => {
    if (!active) return  // no polling behind a hidden tab
    const poll = () => {
      void api.voiceStatus().then(setStatus).catch(() => setStatus(null))
      void api.ttsStatus().then(setTts).catch(() => setTts(null))
    }
    poll()
    const timer = setInterval(poll, 4000)
    void api.voiceClips().then((r) => setClips(r.clips)).catch((e) => setError(errorText(e)))
    void api.voiceGlossary().then((r) => setGlossary(r.terms.join('\n'))).catch((e) => setError(errorText(e)))
    return () => clearInterval(timer)
  }, [active])

  useEffect(() => {
    let stale = false
    api.voiceContext(threadId || null).then(
      (c) => !stale && setContext(c),
      (e) => !stale && setError(errorText(e)),
    )
    return () => {
      stale = true
    }
  }, [threadId])

  const record = () => {
    setLive('')
    setResult(null)
    void dictation.start({
      context: context.text,
      onText: setLive,
      onDone: (r) => {
        setResult(r)
        setReference(r.text)
      },
    })
  }

  const saveClip = () =>
    guard('save', async () => {
      if (!result) return
      const { clip } = await api.saveVoiceClip({
        pcm_b64: toBase64(result.pcm),
        context: result.context,
        terms: context.terms,
        summary: context.summary,
        partial: result.partial,
        final: result.text,
        reference: reference.trim(),
      })
      setClips((prev) => [clip, ...prev])
      setResult(null)
      setLive('')
    })

  const replaceClip = (clip: VoiceClip) => setClips((prev) => prev.map((c) => (c.id === clip.id ? clip : c)))
  const scored = clips.filter((c) => c.reference && c.results)
  const recording = dictation.state === 'recording'
  const dictating = dictation.state !== 'idle'

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-slate-100">Voice</h1>
        <p className="text-xs text-slate-400">
          {status ? STATUS_TEXT[status.status] : 'Speech status unavailable'}
          {status?.error && status.status === 'error' ? `: ${status.error}` : ''}
          {status ? ` · ${status.model}` : ''}
        </p>
      </div>

      {(error || dictation.error) && (
        <div role="alert" className="rounded-lg bg-rose-500/10 border border-rose-500/30 px-4 py-2.5 text-xs text-rose-200 wrap-anywhere">
          {error || dictation.error || speech.error}
        </div>
      )}

      <div className={`${CARD} space-y-3`}>
        <label className="block text-xs text-slate-400">
          Take context from
          <select value={threadId} onChange={(e) => setThreadId(e.target.value)} disabled={dictating} className={`${FIELD} mt-1`}>
            <option value="">Personal glossary only</option>
            {threads.filter((t) => !t.archived).map((t) => (
              <option key={t.id} value={t.id}>{t.title}</option>
            ))}
          </select>
        </label>
        <label className="block text-xs text-slate-400">
          Context sent to the model
          <textarea
            rows={4}
            value={context.text}
            disabled={dictating}
            onChange={(e) => setContext({ ...context, text: e.target.value })}
            className={`${FIELD} mt-1 font-mono text-xs`}
          />
        </label>
        <div className="flex flex-wrap items-center gap-3">
          <button
            onClick={recording ? dictation.stop : record}
            disabled={dictation.state === 'starting' || dictation.state === 'finishing'}
            className={`inline-flex h-[44px] items-center gap-2 rounded-xl px-4 text-sm font-semibold disabled:opacity-40 ${
              recording ? 'bg-rose-500/20 border border-rose-500/40 text-rose-200' : 'bg-cyan-500 hover:bg-cyan-400 text-slate-950'
            }`}
          >
            {recording ? <Square className="h-4 w-4" /> : <Mic className="h-4 w-4" />}
            {recording ? 'Stop' : 'Record'}
          </button>
          {dictating && (
            <button onClick={dictation.cancel} className={BUTTON}>Discard</button>
          )}
          {recording && (
            <div className="h-2 w-32 overflow-hidden rounded-full bg-slate-800" aria-hidden>
              <div className="h-full bg-emerald-400" style={{ width: `${Math.min(100, level(dictation.level))}%` }} />
            </div>
          )}
          <span aria-live="polite" className="text-xs text-slate-400">
            {recording && !dictation.modelReady && 'Recording. Text appears once the model has loaded.'}
            {dictation.state === 'finishing' && 'Final pass…'}
          </span>
        </div>
        {(dictating || live) && !result && (
          <p className="min-h-12 whitespace-pre-wrap rounded-lg bg-slate-950 border border-slate-800 p-3 text-sm text-slate-200">
            {live || '…'}
          </p>
        )}
        {result && (
          <div className="space-y-2">
            <label className="block text-xs text-slate-400">
              Correct this to exactly what you said, then save
              <textarea rows={3} value={reference} onChange={(e) => setReference(e.target.value)} className={`${FIELD} mt-1`} />
            </label>
            <button onClick={saveClip} disabled={busy !== null || !reference.trim()} className={BUTTON}>
              {busy === 'save' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
              Save test clip
            </button>
          </div>
        )}
      </div>

      <div className={`${CARD} space-y-3`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-sm font-semibold text-slate-100">Test clips ({clips.length})</h2>
          <button
            onClick={() =>
              guard('compare', async () => {
                if (status?.status !== 'ready') {
                  setStatus(await api.startVoice())
                  throw new Error('The model is loading. Try again when the status above says it is loaded.')
                }
                for (const c of clips) replaceClip((await api.compareVoiceClip(c.id)).clip)
              })
            }
            disabled={busy !== null || clips.length === 0 || dictating}
            className={BUTTON}
          >
            {busy === 'compare' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            Compare contexts
          </button>
        </div>
        {scored.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs text-slate-300">
              <thead className="text-slate-500">
                <tr>
                  <th className="py-1 pr-4 font-medium">Context</th>
                  <th className="py-1 pr-4 font-medium">Mean word error</th>
                  <th className="py-1 font-medium">Technical terms right</th>
                </tr>
              </thead>
              <tbody className="tabular-nums">
                {(Object.keys(VARIANT_LABEL) as Array<keyof typeof VARIANT_LABEL>).map((v) => {
                  const rows = scored.map((c) => c.results!.find((r) => r.variant === v)!)
                  const wers = rows.map((r) => r.wer ?? 0)
                  const spoken = rows.reduce((n, r) => n + r.terms_spoken, 0)
                  return (
                    <tr key={v} className="border-t border-slate-800">
                      <td className="py-1 pr-4">{VARIANT_LABEL[v]}</td>
                      <td className="py-1 pr-4">{((100 * wers.reduce((a, b) => a + b, 0)) / wers.length).toFixed(1)}%</td>
                      <td className="py-1">{spoken ? `${rows.reduce((n, r) => n + r.term_hits, 0)} / ${spoken}` : '–'}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
        {clips.map((c) => (
          <div key={c.id} className="space-y-2 border-t border-slate-800 pt-3">
            <div className="flex items-center gap-2">
              <audio controls preload="none" src={`/api/voice/clips/${c.id}/audio`} className="h-9 min-w-0 flex-1" />
              <span className="text-xs tabular-nums text-slate-500">{c.seconds}s</span>
              <button
                aria-label="Delete clip"
                onClick={() =>
                  guard('delete', async () => {
                    if (!window.confirm('Delete this recording?')) return
                    await api.deleteVoiceClip(c.id)
                    setClips((prev) => prev.filter((x) => x.id !== c.id))
                  })
                }
                disabled={busy !== null}
                className={BUTTON}
              >
                <Trash2 className="h-3.5 w-3.5" />
              </button>
            </div>
            <p className="text-sm text-slate-200 wrap-anywhere">{c.reference}</p>
            {c.results?.map((r) => (
              <p key={r.variant} className="text-xs text-slate-400 wrap-anywhere">
                <span className="text-slate-500">{VARIANT_LABEL[r.variant]}:</span> {r.text || '(nothing)'}
              </p>
            ))}
          </div>
        ))}
      </div>

      <div className={`${CARD} space-y-3`}>
        <div>
          <h2 className="text-sm font-semibold text-slate-100">Read aloud</h2>
          <p className="text-xs text-slate-400">
            {tts ? STATUS_TEXT[tts.status] : 'Speech status unavailable'}
            {tts?.error && tts.status === 'error' ? `: ${tts.error}` : ''}
            {tts?.device ? ` · ${tts.device}` : ''}
          </p>
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="block text-xs text-slate-400">
            Engine
            <select
              value={tts?.configured_engine ?? 'qwen'}
              disabled={busy !== null || speech.state !== 'idle'}
              onChange={(e) =>
                guard('engine', async () => {
                  await api.saveTtsSettings(e.target.value, '')
                  setTts(await api.ttsStatus())
                })
              }
              className={`${FIELD} mt-1`}
            >
              {TTS_ENGINES.map((o) => (
                <option key={o.id} value={o.id}>{o.label}</option>
              ))}
            </select>
          </label>
          <label className="block text-xs text-slate-400">
            Voice
            <select
              value={tts?.configured_voice ?? ''}
              disabled={busy !== null || speech.state !== 'idle' || !tts?.voices.length}
              onChange={(e) =>
                guard('voice', async () => {
                  await api.saveTtsSettings(tts?.configured_engine ?? 'qwen', e.target.value)
                  setTts(await api.ttsStatus())
                })
              }
              className={`${FIELD} mt-1`}
            >
              {(tts?.voices.length ? tts.voices : [tts?.configured_voice ?? '']).map((v) => (
                <option key={v} value={v}>{v || 'Load the engine to list voices'}</option>
              ))}
            </select>
          </label>
        </div>
        <p className="text-xs text-slate-500">
          {TTS_ENGINES.find((o) => o.id === (tts?.configured_engine ?? 'qwen'))?.note}
          {' Switching engine replaces the model, so the next play reloads it.'}
        </p>
        <textarea rows={2} value={sample} onChange={(e) => setSample(e.target.value)} className={FIELD} />
        <div className="flex flex-wrap items-center gap-3">
          <button
            onClick={() => void speech.speak('voice-sample', sample)}
            disabled={!sample.trim() || busy !== null}
            className={BUTTON}
          >
            {speech.state === 'loading' ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : speech.state === 'playing' ? (
              <Square className="h-3.5 w-3.5" />
            ) : (
              <Speaker className="h-3.5 w-3.5" />
            )}
            {speech.state === 'playing' ? 'Stop' : speech.state === 'loading' ? 'Preparing…' : 'Play sample'}
          </button>
          <span aria-live="polite" className="text-xs text-slate-400">
            {speech.state === 'loading' && tts?.status !== 'ready' && 'Loading the model (once per session)…'}
          </span>
        </div>
      </div>

      <div className={`${CARD} space-y-2`}>
        <label className="block text-sm font-semibold text-slate-100">
          Personal glossary
          <span className="block text-xs font-normal text-slate-400">One term per line, always sent. Keep it short: long lists reduce accuracy.</span>
          <textarea rows={5} value={glossary} onChange={(e) => setGlossary(e.target.value)} className={`${FIELD} mt-2 font-normal`} />
        </label>
        <button
          onClick={() =>
            guard('glossary', async () => {
              setGlossary((await api.saveVoiceGlossary(glossary.split('\n'))).terms.join('\n'))
              setContext(await api.voiceContext(threadId || null))
            })
          }
          disabled={busy !== null || dictating}
          className={BUTTON}
        >
          <Save className="h-3.5 w-3.5" />
          Save glossary
        </button>
      </div>
    </div>
  )
}

/** Peak amplitude to a bar percentage; square root so ordinary speech is visible. */
function level(peak: number): number {
  return Math.sqrt(peak) * 100
}
