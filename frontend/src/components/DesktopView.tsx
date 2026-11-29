import { ExternalLink } from 'lucide-react'

export function DesktopView({ dnsName }: { dnsName?: string | null }) {
  const gateway = dnsName ? `https://${dnsName}/guacamole/` : '/guacamole/'

  return (
    <section className="rounded-2xl border border-slate-800 bg-slate-900/60 p-5 sm:p-6">
      <h1 className="text-xl font-semibold text-slate-100">Remote Desktop</h1>
      <p className="mt-2 max-w-prose text-sm text-slate-400">
        Start a separate Linux desktop session over Tailscale.
      </p>
      <a
        href={gateway}
        target="_blank"
        rel="noopener noreferrer"
        className="mt-5 inline-flex min-h-11 items-center gap-2 rounded-xl border border-slate-700 bg-slate-800 px-4 text-sm font-semibold text-slate-100 hover:bg-slate-700"
      >
        Open Desktop <ExternalLink size={16} aria-hidden="true" />
      </a>
    </section>
  )
}
