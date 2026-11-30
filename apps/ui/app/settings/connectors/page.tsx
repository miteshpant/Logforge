'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import { CloudDownload, Loader2, Play, Plus, Trash2 } from 'lucide-react'
import DashboardLayout from '@/components/layout/DashboardLayout'
import {
  connectorHealth, deleteConnector, listConnectorKinds, listConnectors, runConnector, saveConnector,
  type Connector, type ConnectorKind,
} from '@/lib/api/connectors'

interface Draft { id?: string; name: string; kind: string; config: Record<string, string>; secrets: Record<string, string>; interval: number; enabled: boolean }

const HEALTH_STYLE: Record<string, string> = {
  healthy: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  failing: 'bg-red-500/10 text-red-300 border-red-500/30',
  waiting: 'bg-slate-500/10 text-slate-300 border-slate-500/30',
  paused: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
}

function ago(iso: string | null | undefined): string {
  if (!iso) return 'never'
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 0) return `in ${Math.round(-s / 60)} min`
  if (s < 90) return `${s} s ago`
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  return `${Math.round(s / 3600)} h ago`
}

/**
 * Settings → Connectors (enterprise plan 2.1): sources Logforge polls
 * (Okta, GitHub audit, any JSON API), each with its health. Secrets are
 * write-only: the page shows which are set, never their values.
 */
export default function ConnectorsPage() {
  const [kinds, setKinds] = useState<ConnectorKind[]>([])
  const [items, setItems] = useState<Connector[] | null>(null)
  const [draft, setDraft] = useState<Draft | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const [k, c] = await Promise.all([listConnectorKinds(), listConnectors()])
      setKinds(k.kinds)
      setItems(c.connectors)
    } catch (e: any) {
      setError(e?.message || 'Failed to load connectors')
    }
  }, [])
  useEffect(() => { load() }, [load])

  const kindOf = useMemo(() => Object.fromEntries(kinds.map(k => [k.kind, k])), [kinds])
  const current = draft ? kindOf[draft.kind] : undefined

  const startNew = (kind: string) => {
    const k = kindOf[kind]
    const config = Object.fromEntries((k?.fields || []).filter(f => !f.secret && f.default != null && f.default !== '')
      .map(f => [f.name, String(f.default)]))
    setMessage(null); setError(null)
    setDraft({ name: k?.title || kind, kind, config, secrets: {}, interval: 300, enabled: true })
  }
  const startEdit = (c: Connector) => {
    setMessage(null); setError(null)
    setDraft({ id: c.id, name: c.name, kind: c.kind, config: Object.fromEntries(Object.entries(c.config).map(([k, v]) => [k, String(v)])),
               secrets: {}, interval: c.interval_seconds, enabled: c.enabled })
  }

  const save = async () => {
    if (!draft) return
    setBusy('save'); setError(null); setMessage(null)
    try {
      const secrets = Object.fromEntries(Object.entries(draft.secrets).filter(([, v]) => v))
      await saveConnector({ name: draft.name, kind: draft.kind, config: draft.config, secrets,
                            interval_seconds: draft.interval, enabled: draft.enabled }, draft.id)
      setMessage(`Saved ${draft.name}. It runs within a minute.`)
      setDraft(null)
      await load()
    } catch (e: any) {
      setError(e?.message || 'Failed to save')
    } finally {
      setBusy(null)
    }
  }

  const runNow = async (c: Connector) => {
    setBusy(`run-${c.id}`); setError(null); setMessage(null)
    try {
      const r = await runConnector(c.id)
      if (r.error) setError(`${c.name}: ${r.error}`)
      else setMessage(`${c.name}: ${r.events.toLocaleString()} events queued.`)
      await load()
    } catch (e: any) {
      setError(e?.message || 'Run failed')
    } finally {
      setBusy(null)
    }
  }

  const remove = async (c: Connector) => {
    if (!window.confirm(`Delete ${c.name}? Logforge stops polling it; events already stored stay.`)) return
    try {
      await deleteConnector(c.id)
      setMessage(`Deleted ${c.name}.`)
      await load()
    } catch (e: any) {
      setError(e?.message || 'Failed to delete')
    }
  }

  return (
    <DashboardLayout>
      <div className="p-6 space-y-6">
        <div className="flex items-start justify-between gap-4 flex-wrap">
          <div>
            <h1 className="text-2xl font-bold text-white flex items-center gap-2"><CloudDownload className="w-6 h-6" /> Connectors</h1>
            <p className="text-slate-400 mt-1">Sources Logforge polls: SaaS and cloud APIs that can&apos;t send logs themselves.</p>
          </div>
          <select data-testid="add-connector" className="bg-slate-800 border border-slate-700 rounded px-3 py-2 text-sm text-white"
            value="" onChange={e => e.target.value && startNew(e.target.value)}>
            <option value="">+ Add a connector…</option>
            {kinds.map(k => <option key={k.kind} value={k.kind}>{k.title}</option>)}
          </select>
        </div>
        {message && <p className="text-sm text-emerald-300" data-testid="connectors-message">{message}</p>}
        {error && <p className="text-sm text-red-400" data-testid="connectors-error">{error}</p>}

        {draft && current && (
          <section className="bg-slate-900 border border-slate-700 rounded-lg p-5 space-y-4" data-testid="connector-form">
            <h2 className="text-lg font-semibold text-white flex items-center gap-2">
              <Plus className="w-4 h-4" /> {draft.id ? `Edit ${draft.name}` : `New ${current.title} connector`}
            </h2>
            <p className="text-sm text-slate-400">{current.description}</p>
            <label className="block text-sm text-slate-300">Name
              <input data-testid="connector-name" className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                value={draft.name} onChange={e => setDraft({ ...draft, name: e.target.value })} />
            </label>
            {current.fields.map(f => (
              <label key={f.name} className="block text-sm text-slate-300">
                {f.label}{f.required ? '' : ' (optional)'}
                {f.secret ? (
                  <input type="password" data-testid={`connector-secret-${f.name}`} autoComplete="off"
                    placeholder={draft.id ? 'set: leave empty to keep' : ''}
                    className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                    value={draft.secrets[f.name] || ''} onChange={e => setDraft({ ...draft, secrets: { ...draft.secrets, [f.name]: e.target.value } })} />
                ) : (
                  <input data-testid={`connector-field-${f.name}`}
                    className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                    value={draft.config[f.name] || ''} onChange={e => setDraft({ ...draft, config: { ...draft.config, [f.name]: e.target.value } })} />
                )}
                {f.help && <span className="block text-xs text-slate-500 mt-1">{f.help}</span>}
              </label>
            ))}
            <label className="block text-sm text-slate-300">Poll every
              <select data-testid="connector-interval" className="mt-1 block bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                value={draft.interval} onChange={e => setDraft({ ...draft, interval: Number(e.target.value) })}>
                {[60, 300, 900, 3600].map(s => <option key={s} value={s}>{s < 3600 ? `${s / 60} min` : '1 hour'}</option>)}
              </select>
            </label>
            <div className="flex gap-2">
              <button data-testid="connector-save" onClick={save} disabled={busy === 'save'}
                className="px-4 py-2 bg-blue-600 hover:bg-blue-700 rounded text-white text-sm disabled:opacity-50">
                {busy === 'save' ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Save'}
              </button>
              <button onClick={() => setDraft(null)} className="px-4 py-2 border border-slate-700 rounded text-slate-300 text-sm">Cancel</button>
            </div>
          </section>
        )}

        {items === null ? (
          <p className="text-slate-400 flex items-center gap-2"><Loader2 className="w-4 h-4 animate-spin" /> Loading…</p>
        ) : items.length === 0 ? (
          <p className="text-slate-400" data-testid="connectors-empty">No connectors yet. Add one to start polling a source.</p>
        ) : (
          <table className="w-full text-sm" data-testid="connectors-table">
            <thead className="text-left text-slate-400 border-b border-slate-700">
              <tr><th className="py-2">Connector</th><th>Health</th><th>Last success</th><th>Events (last run / total)</th><th>Next run</th><th></th></tr>
            </thead>
            <tbody>
              {items.map(c => {
                const health = connectorHealth(c)
                return (
                  <tr key={c.id} data-testid="connector-row" className="border-b border-slate-800 align-top">
                    <td className="py-3">
                      <button className="text-white hover:underline text-left" onClick={() => startEdit(c)}>{c.name}</button>
                      <div className="text-xs text-slate-500">{kindOf[c.kind]?.title || c.kind} · every {Math.round(c.interval_seconds / 60)} min</div>
                    </td>
                    <td className="py-3">
                      <span data-testid="connector-health" className={`px-2 py-0.5 rounded border text-xs ${HEALTH_STYLE[health]}`}>{health}</span>
                      {c.state?.last_error && (
                        <div className="text-xs text-red-300 mt-1 max-w-xs break-words" data-testid="connector-error">
                          {c.state.last_error}{c.state.consecutive_failures > 1 ? ` (${c.state.consecutive_failures} in a row)` : ''}
                        </div>
                      )}
                    </td>
                    <td className="py-3 text-slate-300">{ago(c.state?.last_success_at)}</td>
                    <td className="py-3 text-slate-300">{(c.state?.events_last_run ?? 0).toLocaleString()} / {(c.state?.events_total ?? 0).toLocaleString()}</td>
                    <td className="py-3 text-slate-300">{c.enabled ? ago(c.state?.next_run_at) : 'paused'}</td>
                    <td className="py-3 text-right whitespace-nowrap">
                      <button data-testid="connector-run" onClick={() => runNow(c)} disabled={!c.enabled || busy === `run-${c.id}`}
                        className="inline-flex items-center gap-1 px-2 py-1 border border-slate-700 rounded text-slate-200 text-xs disabled:opacity-50 mr-2">
                        {busy === `run-${c.id}` ? <Loader2 className="w-3 h-3 animate-spin" /> : <Play className="w-3 h-3" />} Run now
                      </button>
                      <button onClick={() => remove(c)} className="p-1 text-slate-400 hover:text-red-400" aria-label={`Delete ${c.name}`}>
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
      </div>
    </DashboardLayout>
  )
}
