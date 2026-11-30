/**
 * Detection lifecycle API (enterprise plan 3.2, docs/detection-lifecycle.md).
 */
import { apiClient } from '../api'

export type Stage = 'draft' | 'testing' | 'staged' | 'enabled' | 'disabled'
export const STAGES: Stage[] = ['draft', 'testing', 'staged', 'enabled', 'disabled']
/** The moves the API allows (rule_lifecycle.TRANSITIONS). */
export const NEXT: Record<Stage, Stage[]> = {
  draft: ['testing', 'disabled'],
  testing: ['draft', 'staged', 'disabled'],
  staged: ['testing', 'enabled', 'disabled'],
  enabled: ['staged', 'disabled'],
  disabled: ['draft', 'testing'],
}
export interface StagedMatches { matches: number; last_match: string | null; per_day: { day: string; matches: number }[] }
export interface HistoryEntry {
  rule_id: string; stage: Stage; action: 'transition' | 'backtest' | 'owner'; owner: string; review_by: string | null
  note: string; evidence: Record<string, any>; changed_by: string; changed_at: string
}
export interface RuleLifecycle {
  rule_id: string; stage: Stage; owner: string | null; review_by: string | null; history: HistoryEntry[]
  staged_matches: StagedMatches | null
}
export interface LifecycleSummary {
  rules: (HistoryEntry & { staged_matches: StagedMatches | null })[]
  reviews_due: string[]; counts: Record<Stage, number>
}

async function call<T>(promise: Promise<{ success?: boolean; data?: T; error?: string }>, what: string): Promise<T> {
  const response = await promise
  if (!response.success) throw new Error(response.error || what)
  return response.data as T
}

export const lifecycleSummary = () => call<LifecycleSummary>(apiClient.get('/v1/security/rules/lifecycle'), 'Failed to load the rule lifecycle')
export const ruleLifecycle = (id: string) =>
  call<RuleLifecycle>(apiClient.get(`/v1/security/rules/${encodeURIComponent(id)}/lifecycle`), 'Failed to load the rule lifecycle')
export const moveRule = (id: string, body: { stage: Stage; owner?: string; review_by?: string; note?: string }) =>
  call<{ from: Stage; to: Stage; evidence: Record<string, any> }>(
    apiClient.post(`/v1/security/rules/${encodeURIComponent(id)}/lifecycle`, body), 'The rule could not be moved')
export const setRuleOwner = (id: string, body: { owner: string; review_by?: string; note?: string }) =>
  call(apiClient.put(`/v1/security/rules/${encodeURIComponent(id)}/lifecycle/owner`, body), 'The owner could not be saved')
export const backtestRule = (id: string) =>
  call<{ alerts_total: number; alerts_suppressed?: number; events_scanned: number }>(
    // A backtest replays the tenant's last 7 days: on a busy tenant it can take over a minute.
    apiClient.post(`/v1/security/rules/${encodeURIComponent(id)}/backtest`, {}, { timeoutMs: 180_000 }), 'The backtest failed')
