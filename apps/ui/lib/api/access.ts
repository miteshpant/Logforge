/** Session policies and just-in-time elevated access (enterprise plan Phase 6, docs/enterprise.md). */
import { apiClient } from '../api'

export interface AccessPolicy {
  max_session_hours: number; idle_minutes: number; allowed_networks: string[]; require_mfa: boolean
  elevation: { enabled: boolean; roles: string[]; max_minutes: number; require_approval: boolean }
}
export interface Elevation {
  id: string; user_id: string; user_email: string; role: string; reason: string; minutes: number
  status: 'pending' | 'active' | 'denied' | 'revoked' | 'expired'; requested_at: string; decided_by: string
  decided_at: string | null; expires_at: string | null; note: string
  history: { status: string; by: string; at: string; note: string }[]
}

async function call<T>(promise: Promise<{ success?: boolean; data?: T; error?: string }>, what: string): Promise<T> {
  const response = await promise
  if (!response.success) throw new Error(response.error || what)
  return response.data as T
}

export const getPolicy = () => call<{ policy: AccessPolicy }>(apiClient.get('/v1/access/policy'), 'Failed to load the policy')
export const savePolicy = (policy: AccessPolicy) =>
  call<{ policy: AccessPolicy }>(apiClient.put('/v1/access/policy', { policy }), 'Failed to save the policy')
export const listElevations = () =>
  call<{ elevations: Elevation[]; can_approve: boolean; policy: AccessPolicy['elevation'] }>(
    apiClient.get('/v1/access/elevations'), 'Failed to load access requests')
export const requestElevation = (role: string, minutes: number, reason: string) =>
  call<{ elevation: Elevation }>(apiClient.post('/v1/access/elevations', { role, minutes, reason }), 'Request failed')
export const decideElevation = (id: string, action: 'approve' | 'deny' | 'revoke', note = '') =>
  call<{ elevation: Elevation }>(apiClient.post(`/v1/access/elevations/${id}/${action}`, { note }), `Failed to ${action}`)
