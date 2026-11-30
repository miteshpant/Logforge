/**
 * Collector fleet API (enterprise plan 2.1, docs/fleet.md).
 */
import { apiClient } from '../api'

export type Health = 'online' | 'stale' | 'offline' | 'never_seen'
export interface Collector {
  id: string; hostname: string; os: string; arch: string; agent: string; group: string; labels: Record<string, string>
  enrolled_at: string | null; health: Health; last_seen: string | null; agent_version: string | null
  supervisor_version: string | null; status: string | null; error: string | null; restarts: number; events_sent: number
  config: { state: 'current' | 'pending' | 'failed' | 'unknown'; applied: string | null; wanted: string; revision: number }
  remote_ip: string | null
}
export interface EnrollmentToken { id: string; name: string; group: string; expires_at: string; expired: boolean; created_at: string | null }
export interface GroupConfig { group: string; agent: string; config: string; config_hash: string; revision: number; default?: boolean; updated_at?: string | null }

async function call<T>(promise: Promise<{ success?: boolean; data?: T; error?: string }>, what: string): Promise<T> {
  const response = await promise
  if (!response.success) throw new Error(response.error || what)
  return response.data as T
}

export const listCollectors = () =>
  call<{ collectors: Collector[]; summary: Partial<Record<Health, number>> }>(apiClient.get('/v1/fleet/collectors'), 'Failed to load collectors')
export const moveCollector = (id: string, group: string) =>
  call(apiClient.patch(`/v1/fleet/collectors/${id}`, { group }), 'Failed to move the collector')
export const revokeCollector = (id: string) => call(apiClient.delete(`/v1/fleet/collectors/${id}`), 'Failed to revoke the collector')
export const listTokens = () => call<{ tokens: EnrollmentToken[] }>(apiClient.get('/v1/fleet/enrollment-tokens'), 'Failed to load enrollment tokens')
export const createToken = (body: { name: string; group: string; expires_in_days: number }) =>
  call<EnrollmentToken & { token: string }>(apiClient.post('/v1/fleet/enrollment-tokens', body), 'Failed to create the token')
export const revokeToken = (id: string) => call(apiClient.delete(`/v1/fleet/enrollment-tokens/${id}`), 'Failed to revoke the token')
export const getGroupConfig = (group: string) => call<GroupConfig>(apiClient.get(`/v1/fleet/configs/${group}`), 'Failed to load the configuration')
export const saveGroupConfig = (group: string, config: string) =>
  call<{ revision: number; config_hash: string; warnings: string[] }>(apiClient.put(`/v1/fleet/configs/${group}`, { agent: 'vector', config }), 'Failed to save the configuration')
export const resetGroupConfig = (group: string) => call(apiClient.delete(`/v1/fleet/configs/${group}`), 'Failed to reset the configuration')
