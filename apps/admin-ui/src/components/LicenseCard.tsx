'use client'

import { useEffect, useState } from 'react'
import { AlertTriangle, BadgeCheck, Info, Loader2 } from 'lucide-react'
import { apiRequest } from '@/lib/api'

interface LicenseStatus {
  state: 'free' | 'licensed' | 'over_limit'
  usage: { average_gb_per_day: number; peak_gb_per_day: number; window_days: number; tenants: number;
    daily: { day: string; gb: number }[] }
  limits: { max_gb_per_day: number; max_tenants: number; source: 'free_tier' | 'license' }
  license: null | { licensee: string; license_id: string; expires: string; state: string; days_left?: number }
  notices: { level: 'info' | 'warning'; text: string }[]
}

/** Free-tier usage and the commercial license (LICENSING.md). Informational only. */
export default function LicenseCard() {
  const [status, setStatus] = useState<LicenseStatus | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    apiRequest('/v1/admin/license').then(setStatus).catch(e => setError(e?.message || 'unavailable'))
  }, [])

  if (error) return null  // informational: never in the way
  if (!status) return <div className="bg-white rounded-lg shadow p-4"><Loader2 className="h-4 w-4 animate-spin text-gray-400" /></div>

  const pct = Math.min(100, (status.usage.average_gb_per_day / status.limits.max_gb_per_day) * 100)
  const tone = status.state === 'over_limit' ? 'border-amber-300 bg-amber-50' : 'border-gray-200 bg-white'
  return (
    <section className={`rounded-lg shadow border p-5 space-y-3 ${tone}`} data-testid="license-card">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold text-gray-900 flex items-center gap-2">
          {status.state === 'over_limit' ? <AlertTriangle className="h-4 w-4 text-amber-600" /> : <BadgeCheck className="h-4 w-4 text-green-600" />}
          {status.license && status.limits.source === 'license'
            ? `Licensed to ${status.license.licensee}`
            : 'Free tier'}
        </h2>
        <a href="https://github.com/miteshpant/logforge/blob/main/LICENSING.md" target="_blank" rel="noreferrer"
          className="text-sm text-blue-600 hover:underline">Licensing</a>
      </div>
      <div className="grid gap-3 sm:grid-cols-3 text-sm">
        <div>
          <div className="text-gray-500">Ingest, {status.usage.window_days}-day average</div>
          <div className="text-xl font-semibold text-gray-900" data-testid="license-average">
            {status.usage.average_gb_per_day.toFixed(2)} <span className="text-sm font-normal text-gray-500">of {status.limits.max_gb_per_day} GB/day</span>
          </div>
          <div className="mt-1 h-1.5 rounded bg-gray-200"><div className={`h-1.5 rounded ${pct >= 100 ? 'bg-amber-500' : 'bg-blue-600'}`} style={{ width: `${pct}%` }} /></div>
        </div>
        <div>
          <div className="text-gray-500">Busiest day</div>
          <div className="text-xl font-semibold text-gray-900">{status.usage.peak_gb_per_day.toFixed(2)} <span className="text-sm font-normal text-gray-500">GB</span></div>
        </div>
        <div>
          <div className="text-gray-500">Tenants</div>
          <div className="text-xl font-semibold text-gray-900">{status.usage.tenants} <span className="text-sm font-normal text-gray-500">of {status.limits.max_tenants}</span></div>
        </div>
      </div>
      {status.license && (
        <p className="text-xs text-gray-500">License {status.license.license_id}, {status.license.state}, until {status.license.expires}</p>
      )}
      {status.notices.map((n, i) => (
        <p key={i} className={`text-sm flex gap-2 ${n.level === 'warning' ? 'text-amber-800' : 'text-gray-700'}`} data-testid="license-notice">
          {n.level === 'warning' ? <AlertTriangle className="h-4 w-4 shrink-0 mt-0.5" /> : <Info className="h-4 w-4 shrink-0 mt-0.5" />} {n.text}
        </p>
      ))}
    </section>
  )
}
