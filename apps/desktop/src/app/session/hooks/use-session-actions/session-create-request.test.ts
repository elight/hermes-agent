import { JsonRpcGatewayError } from '@hermes/shared'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const requestGatewayForAgent = vi.fn()

vi.mock('@/store/gateway', () => ({
  requestGatewayForAgent: (...args: unknown[]) => requestGatewayForAgent(...args)
}))

import { createGatewaySession } from './session-create-request'

// Verbatim admission rejections from older backends (tui_gateway/contracts/registry.py).
const rejection = (field: string, suffix = '') =>
  new JsonRpcGatewayError(`invalid params for session.create: ${field}: Extra inputs are not permitted${suffix}`, {
    code: 4000
  })

const OUT_OF_SYNC =
  ' — the client and the Hermes backend are out of sync (different versions); run `hermes update` and restart both'

const PRE_122899_REJECTION = rejection('cwd_explicit', OUT_OF_SYNC) // v0.21.4 – v0.21.5 wording
const V0213_REJECTION = rejection('cwd_explicit') // v0.21.3 wording, no out-of-sync suffix

const params = { cols: 96, cwd: '/work/repo', cwd_explicit: true, profile: 'default', source: 'desktop' }
const route = { connectionId: 'cloud', profile: 'default' }

// `createGatewaySession` mints the wire's `idempotency_key` for every create: the create
// intent (`request_id`) when the caller has one, else this invocation's own. Tests that
// compare the exact sent params match the key by shape, not by a random value.
const keyed = (sent: Record<string, unknown>) => ({ ...sent, idempotency_key: expect.any(String) })
// Vitest leaves a bare `vi.fn()` mock's call tuples untyped; name the params they carry.
const sentParams = (requestGateway: { mock: { calls: Array<Array<unknown>> } }) =>
  requestGateway.mock.calls.map((call: Array<unknown>) => call[1] as Record<string, unknown>)

describe('createGatewaySession', () => {
  beforeEach(() => requestGatewayForAgent.mockReset())

  it('resends once without cwd_explicit (cwd kept) when a pre-#122899 backend rejects the flag', async () => {
    const { cwd_explicit: _flag, ...withoutFlag } = params

    requestGatewayForAgent.mockRejectedValueOnce(PRE_122899_REJECTION).mockResolvedValueOnce({ session_id: 's1' })
    await expect(createGatewaySession(route, params, vi.fn())).resolves.toEqual({ session_id: 's1' })
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(
      2,
      'cloud',
      'default',
      'session.create',
      keyed(withoutFlag),
      undefined,
      undefined,
      { spawnPriority: 'foreground' }
    )
    expect(requestGatewayForAgent.mock.calls[0][3]).toMatchObject(params)

    const requestGateway = vi.fn().mockRejectedValueOnce(V0213_REJECTION).mockResolvedValueOnce({ session_id: 's2' })
    await expect(createGatewaySession(null, params, requestGateway)).resolves.toEqual({ session_id: 's2' })
    expect(sentParams(requestGateway)).toEqual([keyed(params), keyed(withoutFlag)])
  })

  it('drops service_tier (fast kept) for a pre-Ultrafast backend, one rejected field at a time', async () => {
    const tiered = { ...params, fast: true, service_tier: 'ultrafast' }
    const { cwd_explicit: _flag, service_tier: _tier, ...legacy } = tiered

    const requestGateway = vi
      .fn()
      .mockRejectedValueOnce(rejection('service_tier', OUT_OF_SYNC))
      .mockRejectedValueOnce(V0213_REJECTION)
      .mockResolvedValueOnce({ session_id: 's3' })

    await expect(createGatewaySession(null, tiered, requestGateway)).resolves.toEqual({ session_id: 's3' })
    expect(sentParams(requestGateway)).toEqual([
      keyed(tiered),
      keyed({ ...legacy, cwd_explicit: true }),
      keyed(legacy)
    ])
  })

  it('sends the create intent verbatim as the legacy idempotency_key on a timed-out retry', async () => {
    // Acceptance (t_d9e40a18): a create whose response was lost re-sends ONE logical
    // create — the same `request_id` intent carries the same key both times, so the
    // owner's #65410 dedupe returns the original draft instead of minting a duplicate.
    const intent = { cols: 96, cwd: '/work/repo', request_id: 'intent-7', source: 'desktop' }
    const requestGateway = vi
      .fn()
      .mockRejectedValueOnce(new Error('request timed out after 30s: session.create'))
      .mockResolvedValueOnce({ session_id: 's1', stored_session_id: 'st1' })

    await expect(createGatewaySession(null, intent, requestGateway)).rejects.toThrow('request timed out')
    await expect(createGatewaySession(null, intent, requestGateway)).resolves.toEqual({ session_id: 's1', stored_session_id: 'st1' })
    expect(sentParams(requestGateway).map((call: Record<string, unknown>) => call.idempotency_key)).toEqual(['intent-7', 'intent-7'])
    expect(sentParams(requestGateway).map((call: Record<string, unknown>) => call.request_id)).toEqual(['intent-7', 'intent-7'])
  })

  it('mints a create key for an invocation with no caller intent', async () => {
    const requestGateway = vi.fn().mockResolvedValueOnce({ session_id: 's4' })

    await expect(createGatewaySession(null, { cols: 96, source: 'desktop' }, requestGateway)).resolves.toEqual({ session_id: 's4' })
    expect(requestGateway.mock.calls[0][1].idempotency_key).toEqual(expect.any(String))
  })

  it('drops idempotency_key for a pre-#65410 backend, keeping the create working', async () => {
    const intent = { cols: 96, cwd: '/work/repo', request_id: 'intent-9', source: 'desktop' }
    const requestGateway = vi
      .fn()
      .mockRejectedValueOnce(rejection('idempotency_key', OUT_OF_SYNC))
      .mockResolvedValueOnce({ session_id: 's5' })

    await expect(createGatewaySession(null, intent, requestGateway)).resolves.toEqual({ session_id: 's5' })
    const [first, second] = sentParams(requestGateway)
    expect(first.idempotency_key).toBe('intent-9')
    expect(second).not.toHaveProperty('idempotency_key')
  })

  it('never resends on any other failure, even one that mentions the field', async () => {
    const cases: Array<[Error, Record<string, unknown>]> = [
      [new Error('request timed out'), params],
      [new Error('handler error: could not resolve cwd_explicit workspace'), params],
      [rejection('some_newer_field', OUT_OF_SYNC), params],
      // The flag was never sent, so a resend would be identical.
      [PRE_122899_REJECTION, { cwd: '/work/repo' }]
    ]

    for (const [failure, sentParams] of cases) {
      const requestGateway = vi.fn().mockRejectedValue(failure)

      await expect(createGatewaySession(null, sentParams, requestGateway)).rejects.toBe(failure)
      expect(requestGateway).toHaveBeenCalledTimes(1)
    }
  })

  it('drops project_id only on positive unknown-field rejection and never on invalid_project', async () => {
    const withProject = { ...params, project_id: 'p_bundles' }
    const dropped: string[] = []

    // Legacy 4000 rejection naming project_id drops project_id and retries once.
    const gwLegacy = vi
      .fn()
      .mockRejectedValueOnce(rejection('project_id', OUT_OF_SYNC))
      .mockResolvedValueOnce({ session_id: 's4' })
    await expect(
      createGatewaySession(null, withProject, gwLegacy, { onFieldDropped: f => dropped.push(f) })
    ).resolves.toEqual({ session_id: 's4' })
    expect(dropped).toEqual(['project_id'])
    expect(gwLegacy.mock.calls.map(c => c[1])).toEqual([keyed(withProject), keyed(params)])

    // Canonical 4001 invalid_params naming project_id as unknown create field also drops cleanly.
    dropped.length = 0
    const canonicalUnknown = Object.assign(new Error('invalid_params'), {
      code: 4001,
      data: { fields: { project_id: 'unknown create field' }, reason: 'invalid_params' }
    })
    const gwCanonical = vi
      .fn()
      .mockRejectedValueOnce(canonicalUnknown)
      .mockResolvedValueOnce({ session_id: 's5' })
    await expect(
      createGatewaySession(null, withProject, gwCanonical, { onFieldDropped: f => dropped.push(f) })
    ).resolves.toEqual({ session_id: 's5' })
    expect(dropped).toEqual(['project_id'])

    // Capable backend refusing an archived/deleted project with invalid_project NEVER drops project_id.
    dropped.length = 0
    const invalidProjectErr = Object.assign(new Error('invalid_project: unknown or archived project: p_bundles'), {
      code: 4001,
      data: { field: 'project_id', reason: 'invalid_project' }
    })
    const gwCapable = vi.fn().mockRejectedValueOnce(invalidProjectErr)
    await expect(
      createGatewaySession(null, withProject, gwCapable, { onFieldDropped: f => dropped.push(f) })
    ).rejects.toBe(invalidProjectErr)
    expect(gwCapable).toHaveBeenCalledTimes(1)
    expect(dropped).toEqual([])
  })
})
