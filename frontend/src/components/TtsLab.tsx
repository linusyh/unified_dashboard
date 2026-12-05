import { Loader2, RotateCcw, Save, Speaker, Square, Wand2 } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { api, errorText } from '../api/client'
import { useSpeech } from '../hooks/useSpeech'
import type { TtsKnob, TtsOpts, TtsStatus } from '../types/api'

const CARD = 'rounded-xl bg-slate-900/75 border border-slate-800/80 p-4'
const FIELD =
  'w-full rounded-lg bg-slate-950 border border-slate-800 px-3 py-2 text-base md:text-sm text-slate-100 placeholder:text-slate-500 focus:outline-none focus:border-cyan-500'
const BUTTON =
  'inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 hover:bg-slate-700 px-3 py-2 text-xs font-semibold text-slate-200 disabled:opacity-40'
const PRIMARY =
  'inline-flex items-center gap-1.5 rounded-lg border border-cyan-500/50 bg-cyan-500/20 hover:bg-cyan-500/30 px-3 py-2 text-xs font-semibold text-cyan-100 disabled:opacity-40'

const ENGINES = [
  {
    id: 'kokoro',
    label: 'Kokoro-82M (CPU)',
    note: 'Reads text plainly, never improvises, ~15x faster than real time, and leaves both GPUs alone.',
  },
  {
    id: 'qwen',
    label: 'Qwen3-TTS 0.6B (NVIDIA GPU)',
    note: 'Nine acted preset speakers. More expressive but it performs the text, and at 0.6B the sampler drifts. ~2x faster than real time, ~2.6 GB of GPU memory.',
  },
] as const

const STATUS_TEXT: Record<TtsStatus['status'], string> = {
  ready: 'Model loaded',
  loading: 'Loading model…',
  stopped: 'Model not loaded (loads on the first play)',
  not_installed: 'Not installed: run scripts/install-voice.sh',
  error: 'Model failed to load',
}

/** Short texts that expose the things that actually go wrong. */
const PRESETS: { name: string; text: string }[] = [
  {
    name: 'Assistant report',
    text: 'I restarted the FastAPI backend and all three hundred tests pass. Nothing has been committed yet.',
  },
  {
    name: 'Hard words',
    text: 'The agent read the agenda, then queued a Kubernetes cron job. Cache coherence, OAuth, SQLite, nginx, Ryzen, ROCm.',
  },
  {
    name: 'Long sentence',
    text: 'Because the dashboard reads each message in order and only ever makes you wait for the very first chunk, the opening clause is kept deliberately short, and everything after it is synthesised while that clause is still playing.',
  },
  { name: 'Numbers and code', text: 'Build 0.3.10 finished in 4.7 seconds on port 8420, with 2 warnings.' },
  { name: 'Mixed Chinese', text: '这个 agent 已经部署好了,请检查 dashboard 的日志。' },
]

interface Trial {
  id: number
  engine: string
  voice: string
  opts: TtsOpts
  text: string
  url: string
  synthSeconds: number
  audioSeconds: number
  rtf: number
}

const MAX_TRIALS = 12

/** The knobs that are worth sweeping, and the values to sweep them over. */
const SWEEPS: Record<string, (number | string)[]> = {
  temperature: [0.4, 0.55, 0.7, 0.85, 1.0],
  top_k: [1, 10, 20, 50],
  repetition_penalty: [1.0, 1.05, 1.1, 1.2],
  speed: [0.85, 0.95, 1.0, 1.1, 1.25],
}

export function TtsLab({ active = true }: { active?: boolean }) {
  const [tts, setTts] = useState<TtsStatus | null>(null)
  const [engine, setEngine] = useState('kokoro')
  const [voice, setVoice] = useState('')
  const [opts, setOpts] = useState<TtsOpts>({})
  const [text, setText] = useState(PRESETS[0].text)
  const [trials, setTrials] = useState<Trial[]>([])
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const speech = useSpeech()
  const nextId = useRef(1)
  // Object URLs outlive React state, so they are revoked by hand when a trial is dropped.
  const urls = useRef<string[]>([])

  const refresh = useCallback(async () => {
    const live = await api.ttsStatus()
    setTts(live)
    return live
  }, [])

  useEffect(() => {
    void refresh().then((live) => {
      setEngine(live.configured_engine)
      setVoice(live.configured_voice || live.voice)
    })
  }, [refresh])

  // Switching engine clears the saved voice, because voices do not carry across engines; adopt
  // whichever one the newly loaded engine picked for itself.
  useEffect(() => {
    if (!voice && tts?.engine === engine && tts.voice) setVoice(tts.voice)
  }, [voice, engine, tts?.engine, tts?.voice])

  // Poll only while something is loading, so a parked tab is quiet.
  useEffect(() => {
    if (!active || tts?.status !== 'loading') return
    const timer = setInterval(() => void refresh(), 1500)
    return () => clearInterval(timer)
  }, [active, tts?.status, refresh])

  // The Voice tab stays mounted when you switch away, so stop playing into a hidden tab.
  const stopSpeech = speech.stop
  useEffect(() => {
    if (!active) stopSpeech()
  }, [active, stopSpeech])

  useEffect(
    () => () => {
      for (const url of urls.current) URL.revokeObjectURL(url)
    },
    [],
  )

  // The knobs belong to the loaded engine, so re-seed when they arrive or the engine changes.
  const knobs = useMemo<TtsKnob[]>(() => (tts?.engine === engine ? tts.knobs : []), [tts, engine])
  const savedVoice = tts?.configured_voice || tts?.voice || ''
  // Only some options are ever saved, so the rest of the saved default is the engine's own.
  const savedOpts = useMemo<TtsOpts>(() => {
    const out: TtsOpts = {}
    for (const knob of knobs) out[knob.name] = tts?.configured_opts?.[knob.name] ?? knob.default
    return out
  }, [knobs, tts?.configured_opts])

  useEffect(() => {
    if (!knobs.length) return
    setOpts((before) => {
      const seed: TtsOpts = {}
      for (const knob of knobs) seed[knob.name] = before[knob.name] ?? savedOpts[knob.name]
      return seed
    })
  }, [knobs, savedOpts])

  const dirty =
    (!!savedVoice && voice !== savedVoice) || knobs.some((k) => opts[k.name] !== savedOpts[k.name])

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

  const addTrial = useCallback(
    async (useVoice: string, useOpts: TtsOpts) => {
      const clip = await api.speak(text.trim(), useVoice, useOpts)
      const url = URL.createObjectURL(clip.blob)
      urls.current.push(url)
      const trial: Trial = {
        id: nextId.current++,
        engine,
        voice: useVoice,
        opts: useOpts,
        text: text.trim(),
        url,
        synthSeconds: clip.synthSeconds,
        audioSeconds: clip.audioSeconds,
        rtf: clip.rtf,
      }
      setTrials((before) => {
        const kept = [trial, ...before].slice(0, MAX_TRIALS)
        for (const dropped of before.slice(MAX_TRIALS - 1)) {
          URL.revokeObjectURL(dropped.url)
          urls.current = urls.current.filter((u) => u !== dropped.url)
        }
        return kept
      })
      // Play the newest straight away: tuning by ear means hearing it without another click.
      void new Audio(url).play().catch(() => undefined)
    },
    [engine, text],
  )

  const changeEngine = (next: string) =>
    guard('engine', async () => {
      // The engine is fixed when the process starts, so the server is replaced here. Saving it
      // right away is deliberate: an engine you cannot hear is not a choice worth holding back.
      await api.saveTtsSettings(next, '')
      setEngine(next)
      setOpts({})
      const live = await refresh()
      setVoice(live.configured_voice || live.voice)
    })

  const voiceList = tts?.engine === engine && tts.voices?.length ? tts.voices : []
  const recommended = tts?.engine === engine ? (tts.recommended ?? []) : []
  const others = voiceList.filter((v) => !recommended.includes(v))
  const note = (v: string) => (tts?.engine === engine ? tts.notes?.[v] : undefined)
  const sweepable = knobs.filter((k) => (SWEEPS[k.name]?.length ?? 0) > 0 || k.kind === 'choice')

  return (
    <div className="space-y-4">
      <div className={`${CARD} space-y-3`}>
        <div>
          <h2 className="text-sm font-semibold text-slate-100">Default voice</h2>
          <p className="text-xs text-slate-400">
            Used by the Listen button on every assistant message.{' '}
            {tts ? STATUS_TEXT[tts.status] : 'Speech status unavailable'}
            {tts?.error && tts.status === 'error' ? `: ${tts.error}` : ''}
            {tts?.device ? ` · ${tts.device}` : ''}
          </p>
        </div>

        {error && (
          <p className="rounded-lg border border-rose-900/70 bg-rose-950/40 px-3 py-2 text-xs text-rose-200">
            {error}
          </p>
        )}

        <div className="grid gap-3 sm:grid-cols-2">
          <label className="block text-xs text-slate-400">
            Engine
            <select
              value={engine}
              disabled={busy !== null || speech.state !== 'idle'}
              onChange={(e) => void changeEngine(e.target.value)}
              className={`${FIELD} mt-1`}
            >
              {ENGINES.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
          <label className="block text-xs text-slate-400">
            Voice
            <select
              value={voice}
              disabled={busy !== null || !voiceList.length}
              onChange={(e) => setVoice(e.target.value)}
              className={`${FIELD} mt-1`}
            >
              {!voiceList.length && <option value={voice}>{voice || 'Play once to list voices'}</option>}
              {recommended.length > 0 && (
                <optgroup label="Neutral readers">
                  {recommended.map((v) => (
                    <option key={v} value={v}>
                      {v}
                      {note(v) ? ` — ${note(v)}` : ''}
                    </option>
                  ))}
                </optgroup>
              )}
              {others.length > 0 && (
                <optgroup label="Everything else">
                  {others.map((v) => (
                    <option key={v} value={v}>
                      {v}
                      {note(v) ? ` — ${note(v)}` : ''}
                    </option>
                  ))}
                </optgroup>
              )}
            </select>
          </label>
        </div>
        <p className="text-xs text-slate-500">{ENGINES.find((o) => o.id === engine)?.note}</p>

        {knobs.length > 0 && (
          <div className="grid gap-3 sm:grid-cols-2">
            {knobs.map((knob) => (
              <Knob
                key={knob.name}
                knob={knob}
                value={opts[knob.name] ?? savedOpts[knob.name] ?? knob.default}
                disabled={busy !== null}
                onChange={(v) => setOpts((before) => ({ ...before, [knob.name]: v }))}
              />
            ))}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2 border-t border-slate-800 pt-3">
          <button
            onClick={() =>
              void guard('save', async () => {
                await api.saveTtsSettings(engine, voice, opts)
                await refresh()
              })
            }
            disabled={busy !== null || !voice || !dirty}
            className={dirty ? PRIMARY : BUTTON}
          >
            {busy === 'save' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Save className="h-3.5 w-3.5" />}
            {dirty ? 'Save as default' : 'Saved'}
          </button>
          {dirty && (
            <button
              onClick={() => {
                setVoice(savedVoice)
                setOpts(savedOpts)
              }}
              disabled={busy !== null}
              className={BUTTON}
            >
              <RotateCcw className="h-3.5 w-3.5" />
              Revert
            </button>
          )}
          <span className="text-xs text-slate-500">
            {dirty ? `Saved: ${savedVoice || '—'} · ${describe(savedOpts) || 'no settings'}` : 'Chat is using these.'}
          </span>
        </div>
      </div>

      <div className={`${CARD} space-y-3`}>
        <div>
          <h2 className="text-sm font-semibold text-slate-100">Try it out</h2>
          <p className="text-xs text-slate-400">
            Audition the settings above on a line of text. Nothing here changes the default until you save it.
          </p>
        </div>

        <div className="space-y-2">
          <div className="flex flex-wrap gap-1.5">
            {PRESETS.map((p) => (
              <button
                key={p.name}
                onClick={() => setText(p.text)}
                className="rounded-md border border-slate-700 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800"
              >
                {p.name}
              </button>
            ))}
          </div>
          <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)} className={FIELD} />
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => void guard('say', () => addTrial(voice, opts))}
            disabled={!text.trim() || busy !== null}
            className={BUTTON}
          >
            {busy === 'say' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Speaker className="h-3.5 w-3.5" />}
            Say it
          </button>
          <button
            onClick={() =>
              void guard('voices', async () => {
                for (const v of recommended.length ? recommended : voiceList.slice(0, 5)) await addTrial(v, opts)
              })
            }
            disabled={!text.trim() || busy !== null || !voiceList.length}
            className={BUTTON}
            title="Synthesise the same line in each neutral voice"
          >
            {busy === 'voices' ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Wand2 className="h-3.5 w-3.5" />}
            Try every voice
          </button>
          {sweepable.map((knob) => (
            <button
              key={knob.name}
              onClick={() =>
                void guard(knob.name, async () => {
                  const values = knob.kind === 'choice' ? knob.options : SWEEPS[knob.name]
                  for (const value of values) await addTrial(voice, { ...opts, [knob.name]: value })
                })
              }
              disabled={!text.trim() || busy !== null}
              className={BUTTON}
              title={`Synthesise the same line at each ${knob.label.toLowerCase()}`}
            >
              {busy === knob.name ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : null}
              Sweep {knob.label.toLowerCase()}
            </button>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-3 border-t border-slate-800 pt-3">
          <button
            onClick={() => void speech.speak('lab-passage', text, { voice, opts })}
            disabled={!text.trim() || busy !== null}
            className={BUTTON}
            title="Read it in chunks, the way the Listen button does"
          >
            {speech.state === 'loading' ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : speech.state === 'playing' ? (
              <Square className="h-3.5 w-3.5" />
            ) : (
              <Speaker className="h-3.5 w-3.5" />
            )}
            {speech.state === 'playing' ? 'Stop' : speech.state === 'loading' ? 'Preparing…' : 'Play as chunks'}
          </button>
          <span aria-live="polite" className="text-xs text-slate-400">
            {speech.error ??
              (speech.timing
                ? `First sound after ${(speech.timing.firstSoundMs / 1000).toFixed(2)} s · ${speech.timing.segments} chunk${speech.timing.segments === 1 ? '' : 's'}`
                : speech.state === 'loading' && tts?.status !== 'ready'
                  ? 'Loading the model (once per session)…'
                  : '')}
          </span>
        </div>

        {trials.length > 0 && (
          <div className="space-y-2 border-t border-slate-800 pt-3">
            <div className="flex items-center justify-between">
              <h3 className="text-xs font-semibold text-slate-300">Takes (newest first)</h3>
              <button
                onClick={() => {
                  for (const t of trials) URL.revokeObjectURL(t.url)
                  urls.current = []
                  setTrials([])
                }}
                className="text-[11px] text-slate-400 hover:text-slate-200"
              >
                Clear
              </button>
            </div>
            <ul className="space-y-2">
              {trials.map((t) => (
                <li key={t.id} className="rounded-lg border border-slate-800 bg-slate-950/60 p-2">
                  <div className="flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
                    <span className="font-semibold text-slate-200">{t.voice}</span>
                    <span>{t.engine}</span>
                    <span>
                      {t.synthSeconds.toFixed(2)} s for {t.audioSeconds.toFixed(2)} s of audio (RTF {t.rtf.toFixed(2)}
                      )
                    </span>
                    <button
                      onClick={() => {
                        setVoice(t.voice)
                        setOpts(t.opts)
                      }}
                      className="rounded border border-slate-700 px-1.5 py-0.5 hover:bg-slate-800"
                      title="Put this take's voice and settings back in the controls above"
                    >
                      Load settings
                    </button>
                  </div>
                  <div className="mt-1 text-[11px] text-slate-500">{describe(t.opts)}</div>
                  {/* eslint-disable-next-line jsx-a11y/media-has-caption -- the caption is the text above */}
                  <audio controls src={t.url} className="mt-1 h-8 w-full" />
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </div>
  )
}

function describe(opts: TtsOpts): string {
  return Object.entries(opts)
    .map(([k, v]) => `${k} ${v}`)
    .join(' · ')
}

function Knob({
  knob,
  value,
  disabled,
  onChange,
}: {
  knob: TtsKnob
  value: number | boolean | string
  disabled: boolean
  onChange: (value: number | boolean | string) => void
}) {
  if (knob.kind === 'bool') {
    return (
      <label className="flex items-center gap-2 text-xs text-slate-400" title={knob.hint}>
        <input
          type="checkbox"
          checked={Boolean(value)}
          disabled={disabled}
          onChange={(e) => onChange(e.target.checked)}
          className="h-4 w-4 accent-cyan-500"
        />
        {knob.label}
      </label>
    )
  }
  if (knob.kind === 'choice') {
    return (
      <label className="block text-xs text-slate-400" title={knob.hint}>
        {knob.label}
        <select
          value={String(value)}
          disabled={disabled}
          onChange={(e) => onChange(e.target.value)}
          className={`${FIELD} mt-1`}
        >
          {knob.options.map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
        </select>
      </label>
    )
  }
  return (
    <label className="block text-xs text-slate-400" title={knob.hint}>
      <span className="flex items-baseline justify-between">
        <span>{knob.label}</span>
        <span className="font-mono text-slate-300">{String(value)}</span>
      </span>
      <input
        type="range"
        min={knob.min ?? 0}
        max={knob.max ?? 1}
        step={knob.step ?? 0.01}
        value={Number(value)}
        disabled={disabled}
        onChange={(e) => onChange(Number(e.target.value))}
        className="mt-1 w-full accent-cyan-500"
      />
      {knob.hint && <span className="mt-0.5 block text-[11px] text-slate-500">{knob.hint}</span>}
    </label>
  )
}
