import { Check, Copy, Globe, KeyRound, Trash2 } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api, errorText } from '../api/client'
import type { McpToken, McpTokenScope } from '../types/api'
import { copyText } from './CodeBlock'

function ago(ts: number | null): string {
  if (!ts) return 'never'
  const s = Math.max(0, Date.now() / 1000 - ts)
  if (s < 90) return 'just now'
  if (s < 3600) return `${Math.floor(s / 60)} min ago`
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`
  return `${Math.floor(s / 86400)} d ago`
}

function CopyBlock({ label, text }: { label: string; text: string }) {
  const [copied, setCopied] = useState(false)
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] font-medium text-slate-400">{label}</span>
        <button
          type="button"
          onClick={() =>
            void copyText(text).then((ok) => {
              if (!ok) return
              setCopied(true)
              window.setTimeout(() => setCopied(false), 1500)
            })
          }
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-cyan-300 hover:bg-slate-800"
        >
          {copied ? <Check className="h-3 w-3" /> : <Copy className="h-3 w-3" />}
          {copied ? 'Copied' : 'Copy'}
        </button>
      </div>
      <pre className="whitespace-pre-wrap break-all rounded-md border border-slate-800 bg-slate-950 px-2.5 py-2 font-mono text-[11px] text-slate-200">
        {text}
      </pre>
    </div>
  )
}

const CLIENTS = [
  { id: 'claude', label: 'Claude Code' },
  { id: 'codex', label: 'Codex' },
  { id: 'agy', label: 'Antigravity' },
  { id: 'other', label: 'Other' },
] as const
type ClientId = (typeof CLIENTS)[number]['id']

/** Step-by-step setup for the machine where the remote agent runs. */
function ConnectGuide({ url, token }: { url: string; token: string | null }) {
  const [client, setClient] = useState<ClientId>('claude')
  const t = token ?? '<YOUR_TOKEN>'
  const step = 'text-xs leading-relaxed text-slate-300'
  return (
    <div id="mcp-connect-guide" className="space-y-2.5 rounded-lg border border-slate-800 bg-slate-950/40 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Connect an agent</span>
        <div role="tablist" aria-label="Agent CLI" className="inline-flex rounded-md border border-slate-800 bg-slate-950 p-0.5">
          {CLIENTS.map((c) => (
            <button
              key={c.id}
              role="tab"
              type="button"
              aria-selected={client === c.id}
              onClick={() => setClient(c.id)}
              className={`rounded px-2 py-0.5 text-[11px] font-medium ${client === c.id ? 'bg-cyan-500/20 text-cyan-100' : 'text-slate-400 hover:text-slate-200'}`}
            >
              {c.label}
            </button>
          ))}
        </div>
      </div>
      <ol className="list-decimal space-y-2.5 pl-4 marker:text-slate-500">
        <li className={step}>
          {token ? 'Use the token you just created (already filled in below).' : 'Create a token, then replace <YOUR_TOKEN> below with it.'}{' '}
          The other machine must be signed in to your tailnet.
        </li>
        {client === 'claude' && (
          <li className={step}>
            On that machine, run (user scope makes it available in every project):
            <CopyBlock label="Terminal" text={`claude mcp add --scope user --transport http shared-brain ${url} --header "Authorization: Bearer ${t}"`} />
          </li>
        )}
        {client === 'codex' && (
          <>
            <li className={step}>
              Codex reads the token from an environment variable. Add it to that machine's shell profile (for
              example <code className="text-cyan-300">~/.zshrc</code>), then open a new terminal:
              <CopyBlock label="Shell profile" text={`export SHARED_BRAIN_TOKEN="${t}"`} />
            </li>
            <li className={step}>
              Register the server:
              <CopyBlock label="Terminal" text={`codex mcp add shared-brain --url ${url} --bearer-token-env-var SHARED_BRAIN_TOKEN`} />
            </li>
          </>
        )}
        {client === 'agy' && (
          <li className={step}>
            On that machine, run (flags go before the name):
            <CopyBlock label="Terminal" text={`agy mcp add --header "Authorization: Bearer ${t}" shared-brain ${url}`} />
          </li>
        )}
        {client === 'other' && (
          <li className={step}>
            Any MCP client with Streamable HTTP support: point it at the URL with a bearer token, for example
            <CopyBlock
              label="JSON config"
              text={JSON.stringify(
                { mcpServers: { 'shared-brain': { type: 'http', url, headers: { Authorization: `Bearer ${t}` } } } },
                null,
                2,
              )}
            />
          </li>
        )}
        <li className={step}>
          Start a new session of the agent and ask it to use shared-brain, e.g. "search shared-brain for the Hermes thread".
          The token's "last used" time in the Tokens list updates when it connects.
        </li>
      </ol>
    </div>
  )
}

/** Tokens that let agents on other tailnet machines use shared-brain over HTTP (`/mcp`). */
export function RemoteMcpPanel() {
  const [tokens, setTokens] = useState<McpToken[] | null>(null)
  const [name, setName] = useState('')
  const [scope, setScope] = useState<McpTokenScope>('read')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [fresh, setFresh] = useState<{ token: string; record: McpToken } | null>(null)
  const [dnsName, setDnsName] = useState<string | null>(null)
  // Always the tailnet address (what the other machine uses), even when this page is opened locally.
  const url = dnsName ? `https://${dnsName.replace(/\.$/, '')}/mcp` : `${window.location.origin}/mcp`

  const load = () =>
    api
      .mcpTokens()
      .then((res) => setTokens(res.tokens))
      .catch((err) => setError(errorText(err)))

  useEffect(() => {
    void load()
    api
      .tailscaleStatus()
      .then((ts) => setDnsName(ts.dns_name ?? null))
      .catch(() => {})
  }, [])

  const create = async () => {
    if (!name.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      const res = await api.createMcpToken(name.trim(), scope)
      setFresh(res)
      setName('')
      await load()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const revoke = async (t: McpToken) => {
    if (!window.confirm(`Revoke the token "${t.name}"? Agents using it lose access immediately.`)) return
    try {
      await api.revokeMcpToken(t.id)
      if (fresh?.record.id === t.id) setFresh(null)
      await load()
    } catch (err) {
      setError(errorText(err))
    }
  }

  return (
    <div id="remote-mcp-panel" className="space-y-4 rounded-xl border border-slate-800/80 bg-slate-900/75 p-4">
      <div className="flex items-center gap-2">
        <Globe className="h-4 w-4 text-cyan-400" />
        <h2 className="text-sm font-semibold text-slate-100">Remote access</h2>
      </div>
      <p className="text-xs leading-relaxed text-slate-400">
        Agents on your other tailnet machines can use the same shared-brain tools over HTTP at{' '}
        <code className="text-cyan-300">{url}</code>. Each agent needs its own token: <strong>read</strong> searches and
        reads threads, messages and memories; <strong>write</strong> also saves memories and messages your local agents
        (labelled "remote · name"). The address is only reachable inside your tailnet.
      </p>

      <div className="grid grid-cols-1 items-start gap-6 lg:grid-cols-2">
      <div className="min-w-0 space-y-4">
      <form
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault()
          void create()
        }}
      >
        <label className="min-w-[12rem] flex-1">
          <span className="mb-1 block text-[11px] text-slate-400">Token name (machine or agent)</span>
          <input
            name="mcp-token-name"
            autoComplete="off"
            data-1p-ignore="true"
            data-lpignore="true"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="e.g. macbook-claude"
            className="w-full rounded-md border border-slate-800 bg-slate-950 px-2 py-1.5 text-base text-slate-200 focus:border-cyan-500 focus:outline-none md:text-xs"
          />
        </label>
        <div role="radiogroup" aria-label="Token access" className="inline-flex rounded-md border border-slate-800 bg-slate-950 p-0.5">
          {(['read', 'write'] as const).map((s) => (
            <button
              key={s}
              type="button"
              role="radio"
              aria-checked={scope === s}
              onClick={() => setScope(s)}
              className={`rounded px-2.5 py-1 text-xs font-medium ${scope === s ? 'bg-cyan-500/20 text-cyan-100' : 'text-slate-400 hover:text-slate-200'}`}
            >
              {s === 'read' ? 'Read' : 'Read + write'}
            </button>
          ))}
        </div>
        <button
          type="submit"
          disabled={!name.trim() || busy}
          className="inline-flex items-center gap-1.5 rounded-md bg-cyan-500 px-3 py-1.5 text-xs font-semibold text-slate-950 hover:bg-cyan-400 disabled:opacity-40"
        >
          <KeyRound className="h-3.5 w-3.5" />
          Create token
        </button>
      </form>
      {error && <p className="text-xs text-rose-300">{error}</p>}

      {fresh && (
        <div id="mcp-new-token" className="space-y-2.5 rounded-lg border border-amber-500/30 bg-amber-500/5 p-3">
          <p className="text-xs text-amber-200">
            Token <strong>{fresh.record.name}</strong> ({fresh.record.scope}). Copy it now: it isn't shown again. The connect commands already include it.
          </p>
          <CopyBlock label="Token" text={fresh.token} />
          <button type="button" onClick={() => setFresh(null)} className="text-[11px] text-slate-400 hover:text-slate-200">
            Done, hide it
          </button>
        </div>
      )}

      <div className="space-y-1.5 border-t border-slate-800/80 pt-2">
        <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-500">Tokens</div>
        {tokens === null ? (
          <p className="text-xs text-slate-500">Loading…</p>
        ) : tokens.length === 0 ? (
          <p className="text-xs text-slate-500">No tokens yet: remote access is off.</p>
        ) : (
          tokens.map((t) => (
            <div
              key={t.id}
              className="flex items-center justify-between gap-2 rounded-lg border border-slate-800 bg-slate-950/70 px-3 py-2 text-xs"
            >
              <div className="min-w-0">
                <div className="flex items-center gap-2">
                  <span className="truncate font-medium text-slate-100">{t.name}</span>
                  <span
                    className={`rounded px-1.5 py-0.5 text-[10px] font-semibold uppercase ${
                      t.scope === 'write' ? 'bg-amber-500/15 text-amber-300' : 'bg-slate-800 text-slate-300'
                    }`}
                  >
                    {t.scope}
                  </span>
                </div>
                <div className="font-mono text-[10px] text-slate-500">
                  …{t.hint} · last used {ago(t.last_used_at)}
                </div>
              </div>
              <button
                type="button"
                onClick={() => void revoke(t)}
                title="Revoke this token"
                className="inline-flex shrink-0 items-center gap-1 rounded-md border border-rose-500/30 px-2 py-1 text-[11px] text-rose-300 hover:bg-rose-500/10"
              >
                <Trash2 className="h-3 w-3" />
                Revoke
              </button>
            </div>
          ))
        )}
      </div>
      </div>

      <div className="min-w-0">
        <ConnectGuide url={url} token={fresh?.token ?? null} />
      </div>
      </div>
    </div>
  )
}
