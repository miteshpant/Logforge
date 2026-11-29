/**
 * Mutating API calls must fail loudly.
 *
 * apiClient used to report every HTTP error as `{ success: false }`. Most
 * callers wrap mutations in try/catch, so a 4xx/5xx from a save, delete or
 * action never reached the catch block: the UI showed success (or did
 * nothing) while the server had refused the change. That is how the dashboard
 * editor reported failed saves as saved, and the security pages applied
 * statuses the API had rejected.
 *
 * Contract:
 *  - post/put/patch/delete reject with an ApiError on HTTP errors, timeouts and
 *    network failures;
 *  - get keeps resolving to `{ success: false, error }`, because read paths
 *    render empty/error states from it.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiClient, ApiError } from '../api'

function jsonResponse(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  })
}

let fetchMock: ReturnType<typeof vi.fn>

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('mutations reject on failure', () => {
  for (const method of ['post', 'put', 'patch', 'delete'] as const) {
    it(`${method} rejects with ApiError carrying status and server message`, async () => {
      fetchMock.mockResolvedValue(jsonResponse(422, { detail: 'name is required' }))
      const client = new ApiClient()

      const call = method === 'delete'
        ? client.delete('/v1/things/1')
        : client[method]('/v1/things', { a: 1 })

      await expect(call).rejects.toBeInstanceOf(ApiError)
      await expect(call).rejects.toMatchObject({ status: 422, message: 'name is required' })
    })
  }

  it('post rejects on a network failure, with status 0', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'))
    await expect(new ApiClient().post('/v1/things', {})).rejects.toMatchObject({
      name: 'ApiError',
      status: 0,
    })
  })

  it('post still resolves with data on success', async () => {
    fetchMock.mockResolvedValue(jsonResponse(201, { id: 'abc' }))
    const res = await new ApiClient().post('/v1/things', { a: 1 })
    expect(res.success).toBe(true)
    expect(res.data).toEqual({ id: 'abc' })
  })

  it('post takes a longer timeout for slow calls (a backtest), not sent as a fetch option', async () => {
    vi.useFakeTimers()
    try {
      fetchMock.mockImplementation((_url: string, init: RequestInit) => new Promise((resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
        setTimeout(() => resolve(jsonResponse(200, { ok: true })), 60_000)
      }))
      const slow = new ApiClient().post('/v1/slow', {}, { timeoutMs: 180_000 })
      await vi.advanceTimersByTimeAsync(60_000)
      await expect(slow).resolves.toMatchObject({ success: true })
      expect(fetchMock.mock.calls[0][1]).not.toHaveProperty('timeoutMs')
      // Without it, the default 30 s applies.
      const quick = new ApiClient().post('/v1/slow', {})
      const caught = expect(quick).rejects.toMatchObject({ name: 'ApiError' })
      await vi.advanceTimersByTimeAsync(30_000)
      await caught
    } finally {
      vi.useRealTimers()
    }
  })

  it('delete resolves on 204 No Content even when labelled JSON', async () => {
    // FastAPI sends 204 with content-type application/json and no body.
    fetchMock.mockResolvedValue(new Response(null, { status: 204, headers: { 'content-type': 'application/json' } }))
    const res = await new ApiClient().delete('/v1/things/1')
    expect(res.success).toBe(true)
  })

  it('a 401 mutation is retried after a successful token refresh', async () => {
    const client = new ApiClient()
    // first call 401, refresh succeeds, retry succeeds
    fetchMock
      .mockResolvedValueOnce(jsonResponse(401, { detail: 'expired' }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }))
    ;(client as any).tryRefreshAccessToken = vi.fn().mockResolvedValue(true)

    const res = await client.put('/v1/things/1', { a: 2 })
    expect(res.success).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })
})

describe('reads keep the result-object contract', () => {
  it('get resolves to success:false with the server message', async () => {
    fetchMock.mockResolvedValue(jsonResponse(404, { detail: 'not found' }))
    const res = await new ApiClient().get('/v1/things/1')
    expect(res.success).toBe(false)
    expect(res.error).toBe('not found')
  })
})

describe('get query parameters', () => {
  function requestedUrl() {
    return new URL(fetchMock.mock.calls[0][0] as string)
  }

  beforeEach(() => {
    fetchMock.mockResolvedValue(jsonResponse(200, { logs: [] }))
  })

  it('sends a plain params object as the query string', async () => {
    await new ApiClient().get('/v1/logs', { service: 'checkout', limit: 50 })
    expect(requestedUrl().searchParams.get('service')).toBe('checkout')
    expect(requestedUrl().searchParams.get('limit')).toBe('50')
  })

  it('accepts the axios-style { params } wrapper that several pages use', async () => {
    // Previously serialised as `params=[object Object]`, silently dropping
    // every filter and the time range.
    await new ApiClient().get('/v1/logs', { params: { service: 'checkout', start_time: 't0' } })
    const url = requestedUrl()
    expect(url.searchParams.get('service')).toBe('checkout')
    expect(url.searchParams.get('start_time')).toBe('t0')
    expect(url.searchParams.has('params')).toBe(false)
  })

  it('repeats a key for array values', async () => {
    // FastAPI reads `status: List[str]` from repeated keys. Arrays were sent
    // as one comma-joined value (status=new,investigating), which matched no
    // case, so the Cases page's Open view was always empty.
    await new ApiClient().get('/v1/security/cases', { status: ['new', 'investigating'], q: 'x' })
    expect(requestedUrl().searchParams.getAll('status')).toEqual(['new', 'investigating'])
  })

  it('skips undefined and null values', async () => {
    await new ApiClient().get('/v1/logs', { params: { service: undefined, level: null, limit: 10 } })
    expect([...requestedUrl().searchParams.keys()]).toEqual(['limit'])
  })
})
