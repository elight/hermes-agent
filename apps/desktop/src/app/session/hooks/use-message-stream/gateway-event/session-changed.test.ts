import { beforeEach, describe, expect, it, vi } from 'vitest'

import { consumeSessionChanged } from '@/store/session-partial'

import { handleSessionChangedEvent } from './session-changed'
import type { GatewayEventContext } from './types'

vi.mock('@/store/session-partial', () => ({
  consumeSessionChanged: vi.fn()
}))

beforeEach(() => {
  vi.mocked(consumeSessionChanged).mockClear()
})

function context(overrides: {
  connectionId?: string
  fromActiveSource?: boolean
  payload?: unknown
  profile?: string
  type?: string
} = {}): GatewayEventContext {
  const { connectionId, fromActiveSource = true, payload, profile, type = 'session.changed' } = overrides

  const event = {
    ...(connectionId ? { connectionId } : {}),
    ...(profile ? { profile } : {}),
    payload,
    type
  } as GatewayEventContext['event']

  return {
    deps: {} as GatewayEventContext['deps'],
    event,
    explicitSid: '',
    fromActiveSource: () => fromActiveSource,
    isActiveEvent: false,
    occurredAt: 1_700_000_100,
    payload: payload as GatewayEventContext['payload'],
    scheduleConfigRefresh: vi.fn(),
    sessionId: 'focused-chat'
  }
}

describe('handleSessionChangedEvent', () => {
  it('ignores every other event type', () => {
    // The PLURAL tick keeps its old meaning (resync/pre-upgrade fallback):
    // this handler must not claim it, or the change-watcher fallback dies.
    expect(handleSessionChangedEvent(context({ type: 'sessions.changed' }))).toBe(false)
    expect(handleSessionChangedEvent(context({ type: 'session.info' }))).toBe(false)
    expect(consumeSessionChanged).not.toHaveBeenCalled()
  })

  it('claims session.changed from the active source and consumes the partial', () => {
    const claimed = handleSessionChangedEvent(context({ payload: { revision: 4, session_id: 'sess-1' } }))

    expect(claimed).toBe(true)
    expect(consumeSessionChanged).toHaveBeenCalledWith('default', 'sess-1', 4)
  })

  it('namespaces the fence by the emitting backend scope', () => {
    handleSessionChangedEvent(
      context({ connectionId: 'conn-B', payload: { revision: 9, session_id: 'sess-1' }, profile: 'work' })
    )

    expect(consumeSessionChanged).toHaveBeenCalledWith('conn:conn-B::work', 'sess-1', 9)
  })

  it('consumes frames from an inactive source without touching the sidebar', () => {
    const claimed = handleSessionChangedEvent(
      context({ fromActiveSource: false, payload: { revision: 4, session_id: 'sess-1' } })
    )

    expect(claimed).toBe(true)
    expect(consumeSessionChanged).not.toHaveBeenCalled()
  })

  it('consumes malformed frames without moving any fence', () => {
    handleSessionChangedEvent(context({ payload: { session_id: 'sess-1' } }))
    handleSessionChangedEvent(context({ payload: { revision: 'seven', session_id: 'sess-1' } }))
    handleSessionChangedEvent(context({ payload: { revision: 2, session_id: '   ' } }))
    handleSessionChangedEvent(context({ payload: null }))

    expect(consumeSessionChanged).not.toHaveBeenCalled()
  })

  it('drives the refresh from the payload id, never the routed active-session id', () => {
    // The frame is broadcast unscoped; the dispatcher attributes it to the
    // focused chat. The event names a DIFFERENT chat — that is the whole point
    // of the per-session fan-out (a remote delete of a non-focused row).
    const ctx = context({ payload: { revision: 2, session_id: 'other-chat' } })

    expect(ctx.sessionId).toBe('focused-chat')
    expect(handleSessionChangedEvent(ctx)).toBe(true)
    expect(consumeSessionChanged).toHaveBeenCalledWith('default', 'other-chat', 2)
  })
})
