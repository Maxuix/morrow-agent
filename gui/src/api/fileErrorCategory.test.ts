import { describe, expect, it } from 'vitest'
import { ApiClient, ApiError, classifyApiError, type ApiErrorCategory } from './client'

function clientWithResponse(factory: () => Promise<Response> | Response): ApiClient {
  return new ApiClient({
    baseUrl: '',
    token: 't',
    workspaceId: 'ws_1',
    fetchImpl: async () => factory(),
  })
}

async function captureWorkspaceFileInfoError(factory: () => Promise<Response> | Response): Promise<ApiError> {
  const client = clientWithResponse(factory)
  try {
    await client.workspaceFileInfo('docs/target.md')
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError)
    return error as ApiError
  }
  throw new Error('Expected workspaceFileInfo to reject')
}

describe('file error category classification', () => {
  it('classifies HTTP 404 with explicit not_found or file_not_found as not_found', async () => {
    for (const code of ['not_found', 'file_not_found'] as const) {
      const error = await captureWorkspaceFileInfoError(
        () =>
          new Response(JSON.stringify({ error: { code, message: '路径不存在' } }), {
            status: 404,
            headers: { 'content-type': 'application/json' },
          }),
      )
      expect(error.status).toBe(404)
      expect(error.code).toBe(code)
      expect(error.category).toBe('not_found')
      expect(classifyApiError(error)).toBe('not_found')
    }
  })

  it('rejects conflicting 403, 503, and non-404 status codes from being classified as not_found', async () => {
    const cases: Array<{ status: number; code: string; expected: ApiErrorCategory }> = [
      { status: 503, code: 'not_found', expected: 'unavailable' },
      { status: 503, code: 'file_not_found', expected: 'unavailable' },
      { status: 500, code: 'not_found', expected: 'unavailable' },
      { status: 403, code: 'not_found', expected: 'forbidden' },
      { status: 403, code: 'file_not_found', expected: 'forbidden' },
      { status: 400, code: 'not_found', expected: 'client' },
      { status: 400, code: 'file_not_found', expected: 'client' },
      { status: 404, code: 'forbidden', expected: 'forbidden' },
      { status: 404, code: 'cross_workspace', expected: 'forbidden' },
      { status: 404, code: 'unavailable', expected: 'unavailable' },
      { status: 404, code: 'busy', expected: 'unavailable' },
    ]

    for (const { status, code, expected } of cases) {
      const error = await captureWorkspaceFileInfoError(
        () =>
          new Response(JSON.stringify({ error: { code, message: 'conflict' } }), {
            status,
            headers: { 'content-type': 'application/json' },
          }),
      )
      expect(error.category).toBe(expected)
      expect(error.category).not.toBe('not_found')
      expect(classifyApiError(error)).toBe(expected)
    }

    expect(new ApiError(200, 'not_found', 'unexpected').category).toBe('unknown')
    expect(new ApiError(200, 'file_not_found', 'unexpected').category).toBe('unknown')
  })

  it('rejects unstructured 404 and unrecognized error codes from being classified as not_found', async () => {
    const unstructuredReplies: Array<() => Response> = [
      () => new Response('', { status: 404 }),
      () => new Response('<html>404 Not Found</html>', { status: 404, headers: { 'content-type': 'text/html' } }),
      () => new Response('{}', { status: 404, headers: { 'content-type': 'application/json' } }),
      () =>
        new Response(JSON.stringify({ error: { message: 'missing without code' } }), {
          status: 404,
          headers: { 'content-type': 'application/json' },
        }),
      () =>
        new Response(JSON.stringify({ error: { code: null, message: 'null code' } }), {
          status: 404,
          headers: { 'content-type': 'application/json' },
        }),
    ]

    for (const reply of unstructuredReplies) {
      const error = await captureWorkspaceFileInfoError(reply)
      expect(error.status).toBe(404)
      expect(error.code).toBe('unknown')
      expect(error.category).toBe('client')
      expect(classifyApiError(error)).toBe('client')
    }

    for (const code of ['', 'NOT_FOUND', 'model_not_found', 'route_missing', 'unrecognized']) {
      const error = await captureWorkspaceFileInfoError(
        () =>
          new Response(JSON.stringify({ error: { code, message: 'other error' } }), {
            status: 404,
            headers: { 'content-type': 'application/json' },
          }),
      )
      expect(error.category).toBe('client')
      expect(error.category).not.toBe('not_found')
    }

    expect(new ApiError(200, 'unknown', 'unrecognized').category).toBe('unknown')
  })

  it('rejects corrupt responses without misclassifying them as not_found', async () => {
    const corruptOk = await captureWorkspaceFileInfoError(
      () =>
        new Response('<html>502 Bad Gateway', {
          status: 200,
          headers: { 'content-type': 'application/json' },
        }),
    )
    expect(corruptOk.code).toBe('invalid_response')
    expect(corruptOk.category).toBe('invalid_response')

    const explicitInvalid = await captureWorkspaceFileInfoError(
      () =>
        new Response(JSON.stringify({ error: { code: 'invalid_response', message: 'corrupt' } }), {
          status: 404,
          headers: { 'content-type': 'application/json' },
        }),
    )
    expect(explicitInvalid.category).toBe('invalid_response')

    const corruptGateway = await captureWorkspaceFileInfoError(
      () => new Response('Bad Gateway', { status: 502 }),
    )
    expect(corruptGateway.category).toBe('unavailable')
  })

  it('preserves standard status/code mappings and timeout/network classifications', async () => {
    const standardCases: Array<[number, string, ApiErrorCategory]> = [
      [403, 'forbidden', 'forbidden'],
      [403, 'unknown', 'forbidden'],
      [400, 'cross_workspace', 'forbidden'],
      [503, 'unavailable', 'unavailable'],
      [503, 'unknown', 'unavailable'],
      [500, 'internal', 'unavailable'],
      [429, 'busy', 'unavailable'],
      [400, 'invalid', 'client'],
      [409, 'stale', 'client'],
      [422, 'invalid', 'client'],
      [408, 'unknown', 'timeout'],
      [408, 'not_found', 'timeout'],
      [504, 'unknown', 'timeout'],
      [504, 'not_found', 'timeout'],
      [0, 'timeout', 'timeout'],
      [0, 'network_error', 'network'],
      [0, 'unknown', 'network'],
      [0, 'not_found', 'network'],
    ]

    for (const [status, code, expected] of standardCases) {
      expect(new ApiError(status, code, 'msg').category).toBe(expected)
    }

    const timeoutFetch = await captureWorkspaceFileInfoError(() => {
      throw new DOMException('timed out', 'TimeoutError')
    })
    expect(timeoutFetch.code).toBe('timeout')
    expect(timeoutFetch.category).toBe('timeout')

    const abortFetch = await captureWorkspaceFileInfoError(() => {
      throw new DOMException('aborted', 'AbortError')
    })
    expect(abortFetch.code).toBe('timeout')
    expect(abortFetch.category).toBe('timeout')

    const networkFetch = await captureWorkspaceFileInfoError(() => {
      throw new TypeError('Failed to fetch')
    })
    expect(networkFetch.code).toBe('network_error')
    expect(networkFetch.category).toBe('network')

    expect(classifyApiError(new DOMException('timed out', 'TimeoutError'))).toBe('timeout')
    expect(classifyApiError(new DOMException('aborted', 'AbortError'))).toBe('timeout')
    expect(classifyApiError(new Error('plain error'))).toBe('unknown')
  })
})
