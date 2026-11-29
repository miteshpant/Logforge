'use client'

import { useCallback, useEffect, useState } from 'react'
import { Clock, ShieldCheck } from 'lucide-react'
import { decideElevation, getPolicy, listElevations, requestElevation, savePolicy, type AccessPolicy as Policy,
  type Elevation } from '@/lib/api/access'

const field = 'mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white text-sm'
const STATUS: Record<string, string> = {
  pending: 'bg-amber-500/15 text-amber-300', active: 'bg-emerald-500/15 text-emerald-300',
  denied: 'bg-red-500/15 text-red-300', revoked: 'bg-slate-600/30 text-slate-300', expired: 'bg-slate-600/30 text-slate-400',
}

/**
 * Settings → Authentication → Access (Phase 6): just-in-time elevated access (ask, approve, end
 * early) and, for tenant admins, the session policy every request in the tenant is held to.
 */
export default function AccessPolicy() {
  const [policy, setPolicy] = useState<Policy | null>(null)
  const [networks, setNetworks] = useState('')
  const [elevations, setElevations] = useState<Elevation[]>([])
  const [canApprove, setCanApprove] = useState(false)
  const [ask, setAsk] = useState({ role: 'tenant_admin', minutes: 30, reason: '' })
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const out = await listElevations()
      setElevations(out.elevations); setCanApprove(out.can_approve)
      setAsk(a => ({ ...a, role: out.policy.roles[0] || a.role, minutes: Math.min(a.minutes, out.policy.max_minutes) }))
      if (out.can_approve) {
        const p = (await getPolicy()).policy
        setPolicy(p); setNetworks(p.allowed_networks.join('\n'))
      }
    } catch (e: any) { setError(e?.message || 'Failed to load') }
  }, [])
  useEffect(() => { load() }, [load])

  const act = async (fn: () => Promise<unknown>, done: string) => {
    setError(null); setMessage(null)
    try { await fn(); setMessage(done); await load() } catch (e: any) { setError(e?.message || 'Failed') }
  }

  return (
    <div className="space-y-6" data-testid="access-policy">
      {message && <p className="text-sm text-emerald-300" data-testid="access-message">{message}</p>}
      {error && <p className="text-sm text-red-400" data-testid="access-error">{error}</p>}

      <section className="rounded-xl bg-slate-900 border border-slate-800 p-5 space-y-3">
        <h3 className="text-white font-medium flex items-center gap-2"><Clock className="w-4 h-4" /> Just-in-time access</h3>
        <p className="text-sm text-slate-400">Ask for a role for a limited time. {canApprove ? 'Requests from others wait for you or another admin.' : 'A tenant admin approves it; it ends on its own.'}</p>
        <div className="grid gap-3 md:grid-cols-4">
          <label className="text-sm text-slate-300">Role
            <input className={field} value={ask.role} onChange={e => setAsk({ ...ask, role: e.target.value })} data-testid="access-role" />
          </label>
          <label className="text-sm text-slate-300">Minutes
            <input type="number" min={5} className={field} value={ask.minutes}
              onChange={e => setAsk({ ...ask, minutes: Number(e.target.value) })} data-testid="access-minutes" />
          </label>
          <label className="text-sm text-slate-300 md:col-span-2">Why (kept with the request)
            <input className={field} value={ask.reason} placeholder="Rotate the SSO certificate for INC-42"
              onChange={e => setAsk({ ...ask, reason: e.target.value })} data-testid="access-reason" />
          </label>
        </div>
        <button onClick={() => act(() => requestElevation(ask.role, ask.minutes, ask.reason), 'Request sent.')}
          className="px-4 py-2 rounded bg-blue-600 hover:bg-blue-500 text-white text-sm" data-testid="access-request">Request access</button>

        <div className="divide-y divide-slate-800" data-testid="access-elevations">
          {elevations.length === 0 && <p className="text-sm text-slate-500 pt-2">No requests in the last 30 days.</p>}
          {elevations.map(e => (
            <div key={e.id} className="py-3 flex items-start justify-between gap-4" data-testid={`elevation-${e.id}`}>
              <div className="text-sm">
                <p className="text-white">{e.user_email || e.user_id} · {e.role} for {e.minutes} min
                  <span className={`ml-2 text-xs px-2 py-0.5 rounded ${STATUS[e.status] || ''}`}>{e.status}</span></p>
                <p className="text-slate-400">{e.reason}</p>
                <p className="text-xs text-slate-500">Asked {new Date(e.requested_at).toLocaleString()}
                  {e.decided_by && ` · ${e.status} by ${e.decided_by}`}{e.expires_at && e.status === 'active' && ` · until ${new Date(e.expires_at).toLocaleTimeString()}`}
                  {e.note && ` · “${e.note}”`}</p>
              </div>
              <div className="flex gap-2 shrink-0">
                {e.status === 'pending' && canApprove && <>
                  <button onClick={() => act(() => decideElevation(e.id, 'approve'), 'Approved.')} className="px-2 py-1 rounded bg-emerald-700 text-white text-xs">Approve</button>
                  <button onClick={() => act(() => decideElevation(e.id, 'deny'), 'Denied.')} className="px-2 py-1 rounded bg-slate-700 text-white text-xs">Deny</button>
                </>}
                {(e.status === 'active' || e.status === 'pending') &&
                  <button onClick={() => act(() => decideElevation(e.id, 'revoke'), 'Ended.')} className="px-2 py-1 rounded bg-slate-700 text-white text-xs">End</button>}
              </div>
            </div>
          ))}
        </div>
      </section>

      {policy && (
        <section className="rounded-xl bg-slate-900 border border-slate-800 p-5 grid gap-3 md:grid-cols-2" data-testid="session-policy">
          <h3 className="md:col-span-2 text-white font-medium flex items-center gap-2"><ShieldCheck className="w-4 h-4" /> Session policy</h3>
          <label className="text-sm text-slate-300">Longest session, hours (0: platform default)
            <input type="number" min={0} className={field} value={policy.max_session_hours}
              onChange={e => setPolicy({ ...policy, max_session_hours: Number(e.target.value) })} />
          </label>
          <label className="text-sm text-slate-300">Sign out after idle, minutes (0: off)
            <input type="number" min={0} className={field} value={policy.idle_minutes} data-testid="policy-idle"
              onChange={e => setPolicy({ ...policy, idle_minutes: Number(e.target.value) })} />
          </label>
          <label className="text-sm text-slate-300 md:col-span-2">Allowed networks, one CIDR per line (empty: anywhere). Applies to API keys too.
            <textarea rows={3} className={`${field} font-mono`} value={networks} placeholder="203.0.113.0/24"
              onChange={e => setNetworks(e.target.value)} data-testid="policy-networks" />
          </label>
          <label className="text-sm text-slate-300 flex items-center gap-2">
            <input type="checkbox" checked={policy.require_mfa} onChange={e => setPolicy({ ...policy, require_mfa: e.target.checked })} />
            Require two-step sign-in for password sign-ins
          </label>
          <label className="text-sm text-slate-300 flex items-center gap-2">
            <input type="checkbox" checked={policy.elevation.require_approval}
              onChange={e => setPolicy({ ...policy, elevation: { ...policy.elevation, require_approval: e.target.checked } })} />
            Just-in-time access needs a second admin&apos;s approval
          </label>
          <label className="text-sm text-slate-300">Roles that can be requested (comma-separated)
            <input className={field} value={policy.elevation.roles.join(', ')}
              onChange={e => setPolicy({ ...policy, elevation: { ...policy.elevation, roles: e.target.value.split(/[\s,]+/).filter(Boolean) } })} />
          </label>
          <label className="text-sm text-slate-300">Longest grant, minutes
            <input type="number" min={5} className={field} value={policy.elevation.max_minutes}
              onChange={e => setPolicy({ ...policy, elevation: { ...policy.elevation, max_minutes: Number(e.target.value) } })} />
          </label>
          <div className="md:col-span-2">
            <button data-testid="policy-save" className="px-4 py-2 rounded bg-blue-600 hover:bg-blue-500 text-white text-sm"
              onClick={() => act(() => savePolicy({ ...policy, allowed_networks: networks.split(/\s+/).filter(Boolean) }), 'Policy saved.')}>
              Save policy
            </button>
          </div>
        </section>
      )}
    </div>
  )
}
