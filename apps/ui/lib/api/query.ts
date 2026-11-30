import { apiClient } from '../api'

/** Stop a query started with runLogQL(..., queryId); that call then fails with 409.
 *  Errors propagate: the caller (logs page Cancel button) shows them. */
export async function cancelLogQL(queryId: string): Promise<void> {
  await apiClient.delete(`/v1/query/running/${encodeURIComponent(queryId)}`)
}
