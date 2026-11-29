'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import { Copy, KeyRound, Loader2, RotateCcw, Save, Server, Trash2 } from 'lucide-react'
import DashboardLayout from '@/components/layout/DashboardLayout'
import {
  createToken, getGroupConfig, listCollectors, listTokens, moveCollector, resetGroupConfig, revokeCollector,
  revokeToken, saveGroupConfig, type Collector, type EnrollmentToken, type GroupConfig, type Health,
} from '@/lib/api/fleet'

const HEALTH_STYLE: Record<Health, string> = {
  online: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  stale: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  offline: 'bg-red-500/10 text-red-300 border-red-500/30',
  never_seen: 'bg-slate-500/10 text-slate-300 border-slate-500/30',
}
const CONFIG_STYLE: Record<string, string> = {
  current: 'text-emerald-300', pending: 'text-amber-300', failed: 'text-red-300', unknown: 'text-slate-400',
}
const HEALTH_LABEL: Record<Health, string> = { online: 'online', stale: 'stale', offline: 'offline', never_seen: 'never seen' }

function ago(iso: string | null | undefined): string {
  if (!iso) return 'never'
  const s = Math.round((Date.now() - new Date(iso).getTime()) / 1000)
  if (s < 90) return `${Math.max(s, 0)} s ago`
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  if (s < 172800) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

/**
 * Settings → Fleet (enterprise plan 2.1, docs/fleet.md): the Logforge
 * Collectors on your hosts with their health, versions and configuration,
 * enrollment tokens, and the configuration each group runs.
 */
export default function FleetPage() {
  const [collectors, setCollectors] = useState<Collector[] | null>(null)
  const [summary, setSummary] = useState<Partial<Record<Health, number>>>({})
  const [tokens, setTokens] = useState<EnrollmentToken[]>([])
  const [newToken, setNewToken] = useState<{ token: string; group: string } | null>(null)
  const [tokenForm, setTokenForm] = useState({ name: '', group: 'default', days: 7 })
  const [group, setGroup] = useState('default')
  const [config, setConfig] = useState<GroupConfig | null>(null)
  const [draft, setDraft] = useState('')
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const [c, t] = await Promise.all([listCollectors(), listTokens()])
      setCollectors(c.collectors)
      setSummary(c.summary)
      setTokens(t.tokens)
    } catch (e: any) {
      setError(e?.message || 'Failed to load the fleet')
    }
  }, [])
  useEffect(() => {
    load()
    const timer = setInterval(load, 30_000)
    return () => clearInterval(timer)
  }, [load])

  const loadConfig = useCallback(async (g: string) => {
    setConfig(null)
    try {
      const c = await getGroupConfig(g)
      setConfig(c)
      setDraft(c.config)
    } catch (e: any) {
      setError(e?.message || 'Failed to load the configuration')
    }
  }, [])
  useEffect(() => { loadConfig(group) }, [group, loadConfig])

  const groups = useMemo(() => {
    const names = new Set<string>(['default', group, ...tokens.map(t => t.group), ...(collectors || []).map(c => c.group)])
    return Array.from(names).sort()
  }, [collectors, tokens, group])

  const run = async (key: string, action: () => Promise<string | void>) => {
    setBusy(key); setError(null); setMessage(null)
    try {
      const done = await action()
      if (done) setMessage(done)
      await load()
    } catch (e: any) {
      setError(e?.message || 'Something went wrong')
    } finally {
      setBusy(null)
    }
  }

  const issueToken = () => run('token', async () => {
    const t = await createToken({ name: tokenForm.name || `${tokenForm.group} hosts`, group: tokenForm.group,
                                  expires_in_days: tokenForm.days })
    setNewToken({ token: t.token, group: t.group })
    return `Enrollment token created for group ${t.group}. Copy it now: it isn't shown again.`
  })

  const saveConfig = () => run('config', async () => {
    const r = await saveGroupConfig(group, draft)
    await loadConfig(group)
    return `Saved revision ${r.revision} for ${group}; its collectors apply it at their next heartbeat.`
      + (r.warnings.length ? ` Warning: ${r.warnings.join(' ')}` : '')
  })

  const installCommand = newToken
    ? `sudo LOGFORGE_URL=${typeof window !== 'undefined' ? (process.env.NEXT_PUBLIC_API_URL || window.location.origin) : ''} `
      + `LOGFORGE_ENROLLMENT_TOKEN=${newToken.token} sh packages/collector/install.sh`
    : ''

  return (
    <DashboardLayout>
      <div className="p-6 space-y-8">
        <div>
          <h1 className="text-2xl font-bold text-white flex items-center gap-2"><Server className="w-6 h-6" /> Fleet</h1>
          <p className="text-slate-400 mt-1">
            Logforge Collectors on your hosts: health, versions and the configuration each group runs.
          </p>
        </div>
        {message && <p className="text-sm text-emerald-300" data-testid="fleet-message">{message}</p>}
        {error && <p className="text-sm text-red-400" data-testid="fleet-error">{error}</p>}

        <section className="space-y-3">
          <div className="flex gap-2 flex-wrap" data-testid="fleet-summary">
            {(['online', 'stale', 'offline', 'never_seen'] as Health[]).map(h => (
              <span key={h} data-testid={`fleet-summary-${h}`} className={`px-3 py-1 rounded border text-sm ${HEALTH_STYLE[h]}`}>
                {summary[h] || 0} {HEALTH_LABEL[h]}
              </span>
            ))}
          </div>
          {collectors === null ? (
            <p className="text-slate-400 flex items-center gap-2"><Loader2 className="w-4 h-4 animate-spin" /> Loading…</p>
          ) : collectors.length === 0 ? (
            <p className="text-slate-400" data-testid="fleet-empty">No collectors yet. Create an enrollment token below and install one on a host.</p>
          ) : (
            <table className="w-full text-sm" data-testid="collectors-table">
              <thead className="text-left text-slate-400 border-b border-slate-700">
                <tr><th className="py-2">Host</th><th>Health</th><th>Versions</th><th>Group</th><th>Configuration</th><th>Last seen</th><th></th></tr>
              </thead>
              <tbody>
                {collectors.map(c => (
                  <tr key={c.id} data-testid="collector-row" className="border-b border-slate-800 align-top">
                    <td className="py-3">
                      <div className="text-white" data-testid="collector-host">{c.hostname}</div>
                      <div className="text-xs text-slate-500">{[c.os, c.arch].filter(Boolean).join(' · ')}{c.remote_ip ? ` · ${c.remote_ip}` : ''}</div>
                      {Object.keys(c.labels).length > 0 && (
                        <div className="text-xs text-slate-500">{Object.entries(c.labels).map(([k, v]) => `${k}=${v}`).join(', ')}</div>
                      )}
                    </td>
                    <td className="py-3">
                      <span data-testid="collector-health" className={`px-2 py-0.5 rounded border text-xs ${HEALTH_STYLE[c.health]}`}>{HEALTH_LABEL[c.health]}</span>
                      {c.restarts > 0 && <div className="text-xs text-amber-300 mt-1">{c.restarts} restart{c.restarts > 1 ? 's' : ''}</div>}
                    </td>
                    <td className="py-3 text-slate-300 text-xs">
                      <div data-testid="collector-agent-version">{c.agent_version || '—'}</div>
                      <div className="text-slate-500">supervisor {c.supervisor_version || '—'}</div>
                    </td>
                    <td className="py-3">
                      <select data-testid="collector-group" value={c.group} disabled={busy === `move-${c.id}`}
                        className="bg-slate-800 border border-slate-700 rounded px-2 py-1 text-xs text-white"
                        onChange={e => run(`move-${c.id}`, async () => {
                          await moveCollector(c.id, e.target.value)
                          return `${c.hostname} moves to ${e.target.value} at its next heartbeat.`
                        })}>
                        {groups.map(g => <option key={g} value={g}>{g}</option>)}
                      </select>
                    </td>
                    <td className="py-3">
                      <span data-testid="collector-config" className={`text-xs ${CONFIG_STYLE[c.config.state]}`}>{c.config.state}</span>
                      {c.error && <div className="text-xs text-red-300 mt-1 max-w-xs break-words" data-testid="collector-error">{c.error}</div>}
                    </td>
                    <td className="py-3 text-slate-300">{ago(c.last_seen)}</td>
                    <td className="py-3 text-right">
                      <button aria-label={`Revoke ${c.hostname}`} data-testid="collector-revoke" className="p-1 text-slate-400 hover:text-red-400"
                        onClick={() => window.confirm(`Revoke ${c.hostname}? Its key stops working and its collector stops Vector.`)
                          && run(`revoke-${c.id}`, async () => { await revokeCollector(c.id); return `Revoked ${c.hostname}.` })}>
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>

        <section className="bg-slate-900 border border-slate-700 rounded-lg p-5 space-y-4" data-testid="enrollment">
          <h2 className="text-lg font-semibold text-white flex items-center gap-2"><KeyRound className="w-4 h-4" /> Enroll collectors</h2>
          <div className="flex gap-3 flex-wrap items-end">
            <label className="text-sm text-slate-300">Name
              <input data-testid="token-name" className="mt-1 block bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                placeholder="web hosts" value={tokenForm.name} onChange={e => setTokenForm({ ...tokenForm, name: e.target.value })} />
            </label>
            <label className="text-sm text-slate-300">Group
              <input data-testid="token-group" className="mt-1 block bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                value={tokenForm.group} onChange={e => setTokenForm({ ...tokenForm, group: e.target.value.toLowerCase() })} />
            </label>
            <label className="text-sm text-slate-300">Expires after
              <select className="mt-1 block bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white"
                value={tokenForm.days} onChange={e => setTokenForm({ ...tokenForm, days: Number(e.target.value) })}>
                {[1, 7, 30, 90, 365].map(d => <option key={d} value={d}>{d === 1 ? '1 day' : `${d} days`}</option>)}
              </select>
            </label>
            <button data-testid="token-create" onClick={issueToken} disabled={busy === 'token'}
              className="px-4 py-2 bg-blue-600 hover:bg-blue-700 rounded text-white text-sm disabled:opacity-50">
              {busy === 'token' ? <Loader2 className="w-4 h-4 animate-spin" /> : 'Create token'}
            </button>
          </div>
          {newToken && (
            <div className="space-y-2" data-testid="token-created">
              <p className="text-sm text-slate-300">On each host (with Vector installed), run:</p>
              <div className="flex items-start gap-2">
                <code data-testid="install-command" className="flex-1 block bg-slate-950 border border-slate-700 rounded p-3 text-xs text-emerald-200 break-all">{installCommand}</code>
                <button aria-label="Copy the install command" className="p-2 text-slate-400 hover:text-white"
                  onClick={() => navigator.clipboard?.writeText(installCommand)}><Copy className="w-4 h-4" /></button>
              </div>
            </div>
          )}
          {tokens.length > 0 && (
            <table className="w-full text-sm" data-testid="tokens-table">
              <thead className="text-left text-slate-400 border-b border-slate-700"><tr><th className="py-2">Token</th><th>Group</th><th>Expires</th><th></th></tr></thead>
              <tbody>
                {tokens.map(t => (
                  <tr key={t.id} data-testid="token-row" className="border-b border-slate-800">
                    <td className="py-2 text-white">{t.name}</td>
                    <td className="py-2 text-slate-300">{t.group}</td>
                    <td className={`py-2 ${t.expired ? 'text-red-300' : 'text-slate-300'}`}>{t.expired ? 'expired' : new Date(t.expires_at).toLocaleDateString()}</td>
                    <td className="py-2 text-right">
                      <button aria-label={`Revoke token ${t.name}`} className="p-1 text-slate-400 hover:text-red-400"
                        onClick={() => run(`rt-${t.id}`, async () => { await revokeToken(t.id); return `Revoked ${t.name}; collectors already enrolled keep working.` })}>
                        <Trash2 className="w-4 h-4" />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>

        <section className="bg-slate-900 border border-slate-700 rounded-lg p-5 space-y-4" data-testid="group-config">
          <div className="flex items-center justify-between flex-wrap gap-3">
            <h2 className="text-lg font-semibold text-white">Group configuration</h2>
            <select data-testid="config-group" value={group} onChange={e => setGroup(e.target.value)}
              className="bg-slate-800 border border-slate-700 rounded px-3 py-2 text-sm text-white">
              {groups.map(g => <option key={g} value={g}>{g}</option>)}
            </select>
          </div>
          <p className="text-sm text-slate-400" data-testid="config-origin">
            {!config ? 'Loading…' : config.default
              ? `${config.group}: the built-in default (auth, syslog and audit logs, for the linux pack).`
              : `${config.group}: revision ${config.revision}.`}
            {' '}Vector TOML; send to Logforge with <code className="text-slate-300">{'${LOGFORGE_ENDPOINT}'}</code> and{' '}
            <code className="text-slate-300">{'${LOGFORGE_COLLECTOR_KEY}'}</code>. A collector whose Vector rejects it keeps its previous configuration.
          </p>
          <textarea data-testid="config-editor" spellCheck={false} value={draft} disabled={!config} onChange={e => setDraft(e.target.value)}
            className="w-full h-80 bg-slate-950 border border-slate-700 rounded p-3 font-mono text-xs text-slate-200" />
          <div className="flex gap-2">
            <button data-testid="config-save" onClick={saveConfig} disabled={busy === 'config' || draft === config?.config}
              className="inline-flex items-center gap-1 px-4 py-2 bg-blue-600 hover:bg-blue-700 rounded text-white text-sm disabled:opacity-50">
              {busy === 'config' ? <Loader2 className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />} Save and push
            </button>
            {!config?.default && (
              <button data-testid="config-reset" onClick={() => run('reset', async () => { await resetGroupConfig(group); await loadConfig(group); return `${group} uses the default configuration again.` })}
                className="inline-flex items-center gap-1 px-4 py-2 border border-slate-700 rounded text-slate-300 text-sm">
                <RotateCcw className="w-4 h-4" /> Use the default
              </button>
            )}
          </div>
        </section>
      </div>
    </DashboardLayout>
  )
}
