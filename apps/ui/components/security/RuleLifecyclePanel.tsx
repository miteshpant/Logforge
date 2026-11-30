'use client'

import { useCallback, useEffect, useState } from 'react'
import { FlaskConical, Loader2, X } from 'lucide-react'
import {
  backtestRule, moveRule, NEXT, ruleLifecycle, setRuleOwner, type RuleLifecycle, type Stage,
} from '@/lib/api/ruleLifecycle'

export const STAGE_STYLE: Record<Stage, string> = {
  draft: 'bg-slate-500/10 text-slate-300 border-slate-500/30',
  testing: 'bg-sky-500/10 text-sky-300 border-sky-500/30',
  staged: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  enabled: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  disabled: 'bg-red-500/10 text-red-300 border-red-500/30',
}
const MOVE_LABEL: Record<Stage, string> = {
  draft: 'Back to draft', testing: 'Move to testing', staged: 'Stage (count, don’t alert)',
  enabled: 'Enable (alert)', disabled: 'Disable',
}

/**
 * A rule's detection lifecycle (enterprise plan 3.2): stage, owner, review
 * date, what it matched while staged, backtest, moves, and its history.
 */
export default function RuleLifecyclePanel({ ruleId, title, onClose, onChanged }: {
  ruleId: string; title: string; onClose: () => void; onChanged?: () => void
}) {
  const [data, setData] = useState<RuleLifecycle | null>(null)
  const [owner, setOwner] = useState('')
  const [reviewBy, setReviewBy] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const d = await ruleLifecycle(ruleId)
      setData(d)
      // Keep what the user typed unless the rule has its own (a backtest reloads this).
      setOwner(prev => d.owner || prev)
      setReviewBy(prev => d.review_by || prev)
    } catch (e: any) {
      setError(e?.message || 'Failed to load the lifecycle')
    }
  }, [ruleId])
  useEffect(() => { load() }, [load])

  const act = async (key: string, fn: () => Promise<string>) => {
    setBusy(key); setError(null); setMessage(null)
    try {
      setMessage(await fn())
      await load()
      onChanged?.()
    } catch (e: any) {
      setError(e?.message || 'Something went wrong')
    } finally {
      setBusy(null)
    }
  }

  const staged = data?.staged_matches
  const peak = Math.max(1, ...(staged?.per_day || []).map(d => d.matches))

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50" data-testid="lifecycle-panel">
      <div className="bg-slate-900 border border-slate-700 rounded-xl shadow-xl w-full max-w-3xl max-h-[90vh] overflow-y-auto p-6 space-y-5">
        <div className="flex items-start justify-between gap-4">
          <div>
            <h3 className="text-lg font-semibold text-white">{title}</h3>
            <p className="text-xs text-slate-500 font-mono">{ruleId}</p>
          </div>
          <button aria-label="Close" onClick={onClose} className="p-2 hover:bg-white/5 rounded-lg text-slate-300"><X className="w-5 h-5" /></button>
        </div>
        {!data ? (
          <p className="text-slate-400 flex items-center gap-2"><Loader2 className="w-4 h-4 animate-spin" /> Loading…</p>
        ) : (
          <>
            <div className="flex items-center gap-3 flex-wrap">
              <span data-testid="lifecycle-stage" className={`px-3 py-1 rounded border text-sm ${STAGE_STYLE[data.stage]}`}>{data.stage}</span>
              <span className="text-sm text-slate-400">
                {data.history.length === 0 ? 'No lifecycle yet: the rule alerts as it always has.' :
                  `Owner ${data.owner || '—'}${data.review_by ? ` · review by ${data.review_by}` : ''}`}
              </span>
            </div>

            {staged && (
              <div data-testid="lifecycle-staged" className="space-y-2">
                <p className="text-sm text-slate-300">
                  While staged it would have alerted <strong className="text-amber-300" data-testid="lifecycle-staged-total">{staged.matches}</strong> times
                  in the last 30 days{staged.last_match ? ` (last ${new Date(staged.last_match).toLocaleString()})` : ''}.
                </p>
                <div className="flex items-end gap-1 h-16">
                  {staged.per_day.map(d => (
                    <div key={d.day} title={`${d.day}: ${d.matches}`} className="flex-1 bg-amber-500/40 rounded-t"
                      style={{ height: `${Math.max(6, (100 * d.matches) / peak)}%` }} />
                  ))}
                </div>
              </div>
            )}

            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              <label className="text-sm text-slate-300">Owner
                <input data-testid="lifecycle-owner" value={owner} onChange={e => setOwner(e.target.value)}
                  className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white" placeholder="who answers for it" />
              </label>
              <label className="text-sm text-slate-300">Review by
                <input data-testid="lifecycle-review" type="date" value={reviewBy} onChange={e => setReviewBy(e.target.value)}
                  className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white" />
              </label>
              <label className="text-sm text-slate-300">Note
                <input data-testid="lifecycle-note" value={note} onChange={e => setNote(e.target.value)}
                  className="mt-1 w-full bg-slate-800 border border-slate-700 rounded px-3 py-2 text-white" placeholder="why" />
              </label>
            </div>

            <div className="flex flex-wrap gap-2">
              {NEXT[data.stage].map(to => (
                <button key={to} data-testid={`lifecycle-move-${to}`} disabled={!!busy}
                  onClick={() => act(`move-${to}`, async () => {
                    const r = await moveRule(ruleId, { stage: to, owner: owner.trim(), review_by: reviewBy || undefined, note: note || undefined })
                    setNote('')
                    const why = r.evidence?.fixtures ? ' (fixtures passed)' : r.evidence?.backtest ? ` (backtest: ${r.evidence.backtest.alerts_total ?? 0} alerts)` : ''
                    return `Moved from ${r.from} to ${r.to}${why}.`
                  })}
                  className="px-3 py-2 rounded border border-slate-600 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50">
                  {busy === `move-${to}` ? <Loader2 className="w-4 h-4 animate-spin" /> : MOVE_LABEL[to]}
                </button>
              ))}
              <button data-testid="lifecycle-backtest" disabled={!!busy}
                onClick={() => act('backtest', async () => {
                  const r = await backtestRule(ruleId)
                  return `Backtest over the last 7 days: ${r.alerts_total} alert${r.alerts_total === 1 ? '' : 's'} on ${r.events_scanned.toLocaleString()} events.`
                })}
                className="inline-flex items-center gap-1 px-3 py-2 rounded bg-blue-600 hover:bg-blue-700 text-sm text-white disabled:opacity-50">
                {busy === 'backtest' ? <Loader2 className="w-4 h-4 animate-spin" /> : <FlaskConical className="w-4 h-4" />} Backtest
              </button>
              {data.history.length > 0 && (
                <button data-testid="lifecycle-save-owner" disabled={!!busy || !owner}
                  onClick={() => act('owner', async () => {
                    await setRuleOwner(ruleId, { owner, review_by: reviewBy || undefined, note: note || undefined })
                    return `Owner set to ${owner}.`
                  })}
                  className="px-3 py-2 rounded border border-slate-600 text-sm text-slate-200 hover:bg-white/5 disabled:opacity-50">Save owner</button>
              )}
            </div>
            {message && <p className="text-sm text-emerald-300" data-testid="lifecycle-message">{message}</p>}
            {error && <p className="text-sm text-red-400" data-testid="lifecycle-error">{error}</p>}

            {data.history.length > 0 && (
              <div>
                <h4 className="text-sm font-semibold text-slate-300 mb-2">History</h4>
                <ol className="space-y-1 text-sm" data-testid="lifecycle-history">
                  {[...data.history].reverse().map((h, i) => (
                    <li key={i} className="flex gap-3 text-slate-300" data-testid="lifecycle-history-entry">
                      <span className="text-slate-500 w-40 shrink-0">{new Date(h.changed_at).toLocaleString()}</span>
                      <span>
                        {h.action === 'transition' ? <>moved to <strong>{h.stage}</strong></> :
                          h.action === 'backtest' ? <>backtest: {h.evidence?.alerts_total ?? 0} alerts on {(h.evidence?.events_scanned ?? 0).toLocaleString()} events</> :
                          <>owner {h.owner}{h.review_by ? `, review by ${h.review_by}` : ''}</>}
                        {h.evidence?.fixtures && ' (fixtures passed)'}
                        {h.note && <span className="text-slate-500"> — {h.note}</span>}
                        <span className="text-slate-500"> · {h.changed_by || 'system'}</span>
                      </span>
                    </li>
                  ))}
                </ol>
              </div>
            )}
          </>
        )}
      </div>
    </div>
  )
}
