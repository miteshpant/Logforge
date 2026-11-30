'use client'

import { useState } from 'react'
import type { RiskDay } from '@/lib/api/entities'

/**
 * An entity's stored risk per day (enterprise plan 3.3): one bar per day the
 * daily job ran, on a fixed 0-100 scale. Hovering a day shows its score,
 * alerts and the main factor.
 */
export default function RiskHistoryChart({ days }: { days: RiskDay[] }) {
  const [hover, setHover] = useState<number | null>(null)
  if (days.length === 0) {
    return <p className="text-sm text-slate-400" data-testid="risk-history-empty">No daily risk stored yet: the job writes it hourly.</p>
  }
  const shown = hover ?? days.length - 1
  const d = days[shown]
  const peak = days.reduce((best, x, i) => (x.score > days[best].score ? i : best), 0)
  return (
    <div className="space-y-2" data-testid="risk-history">
      <p className="text-xs text-slate-400 min-h-4 pb-1" data-testid="risk-history-readout">
        <span className="text-slate-200">{new Date(d.day + 'T00:00:00Z').toLocaleDateString(undefined, { timeZone: 'UTC', month: 'short', day: 'numeric' })}</span>
        {' · '}risk <span className="text-slate-100 font-semibold">{d.score}</span>
        {' · '}{d.alerts} alert{d.alerts === 1 ? '' : 's'}
        {d.top_factor ? <> · {d.top_factor}</> : null}
        {d.source === 'replay' ? <span className="text-slate-500"> (replayed from alerts)</span> : null}
      </p>
      <div className="flex gap-2">
        <div className="flex flex-col justify-between text-[10px] text-slate-500 h-24 py-0.5"><span>100</span><span>0</span></div>
        <div className="flex-1 relative h-24 border-b border-white/15">
          <div className="absolute inset-x-0 top-1/2 border-t border-white/5" />
          <div className="absolute inset-0 flex items-end gap-[2px]" onMouseLeave={() => setHover(null)}>
            {days.map((x, i) => (
              <div key={x.day} className="flex-1 h-full flex items-end cursor-default" onMouseEnter={() => setHover(i)}
                data-testid="risk-history-day" data-score={x.score} aria-label={`${x.day}: risk ${x.score}`}>
                <div className={`w-full rounded-t ${i === shown ? 'bg-blue-300' : 'bg-blue-500/70'}`}
                  style={{ height: x.score > 0 ? `${Math.max(x.score, 2)}%` : '1px' }} />
              </div>
            ))}
          </div>
        </div>
      </div>
      <div className="flex justify-between text-[10px] text-slate-500 pl-6">
        <span>{days[0].day}</span>
        {days[peak].score > 0 && <span>peak {days[peak].score} on {days[peak].day}</span>}
        <span>{days[days.length - 1].day}</span>
      </div>
    </div>
  )
}
