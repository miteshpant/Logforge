/**
 * Pull connectors API (enterprise plan 2.1): sources Logforge polls.
 */
import { apiClient } from '../api'

export interface ConnectorField { name: string; label: string; secret: boolean; required: boolean; default: any; help: string }
export interface ConnectorKind { kind: string; title: string; description: string; service: string; fields: ConnectorField[] }
export interface ConnectorState {
  checkpoint: Record<string, any>; next_run_at: string | null; last_run_at: string | null; last_success_at: string | null
  last_error: string; consecutive_failures: number; events_last_run: number; events_total: number
}
export interface Connector {
  id: string; name: string; kind: string; config: Record<string, any>; interval_seconds: number; enabled: boolean
  secrets_set: string[]; state: ConnectorState | null; updated_at: string
}
export interface RunResult { id: string; events: number; error: string | null; next_run_at: string }

async function call<T>(promise: Promise<{ success?: boolean; data?: T; error?: string }>, what: string): Promise<T> {
  const response = await promise
  if (!response.success) throw new Error(response.error || what)
  return response.data as T
}

export const listConnectorKinds = () => call<{ kinds: ConnectorKind[] }>(apiClient.get('/v1/connectors/kinds'), 'Failed to load connector kinds')
export const listConnectors = () => call<{ connectors: Connector[] }>(apiClient.get('/v1/connectors'), 'Failed to load connectors')
export const saveConnector = (body: { name: string; kind: string; config: Record<string, any>; secrets?: Record<string, string>; interval_seconds?: number; enabled?: boolean }, id?: string) =>
  call<{ connector: Connector }>(id ? apiClient.put(`/v1/connectors/${id}`, body) : apiClient.post('/v1/connectors', body), 'Failed to save the connector')
export const deleteConnector = (id: string) => call(apiClient.delete(`/v1/connectors/${id}`), 'Failed to delete the connector')
export const runConnector = (id: string) => call<RunResult>(apiClient.post(`/v1/connectors/${id}/run`, {}), 'The run failed to start')

/** healthy | failing | waiting (never run) | paused */
export function connectorHealth(c: Connector): 'healthy' | 'failing' | 'waiting' | 'paused' {
  if (!c.enabled) return 'paused'
  if (!c.state || !c.state.last_run_at) return 'waiting'
  return c.state.consecutive_failures > 0 ? 'failing' : 'healthy'
}
