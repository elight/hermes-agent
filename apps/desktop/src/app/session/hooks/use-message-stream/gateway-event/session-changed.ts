import { registryBackendScopeKey } from '@hermes/shared'

import { consumeSessionChanged } from '@/store/session-partial'

import type { GatewayEventContext } from './types'

/**
 * `session.changed` — the per-session tombstone fan-out (server PR #444).
 *
 * Deliberately NOT routed through `notifySessionsChanged()`: that tick drives
 * the coalesced FULL-LIST re-pull in use-background-sync, and the full-list
 * fetch is banned from this signal (it re-bakes ghost rows from a pre-delete
 * snapshot — the exact bug this event replaces). The plural `sessions.changed`
 * keeps its old meaning for resync/pre-upgrade fallback, untouched.
 *
 * `ctx.sessionId` is unusable here: the frame is broadcast unscoped, so the
 * dispatcher's active-session fallback would attribute it to whatever chat is
 * on screen. The payload names the session that actually moved, and that id —
 * not the routed one — drives the partial refresh. The refresh mechanism
 * (fence, single-flight, tombstone drop) lives in `@/store/session-partial`.
 */
export function handleSessionChangedEvent(ctx: GatewayEventContext): boolean {
  const { event } = ctx

  if ((event.type as string) !== 'session.changed') {
    return false
  }

  // Only the active source's gateway speaks for the sidebar — the same rule
  // the change-watcher broadcasts follow. The scope key also namespaces the
  // revision fence: revisions are monotonic per profile PER GATEWAY, so two
  // connections exposing a 'default' profile never share a counter.
  if (!ctx.fromActiveSource()) {
    return true
  }

  const record = ctx.payload as Record<string, unknown> | undefined
  const sessionId = typeof record?.session_id === 'string' ? record.session_id.trim() : ''
  const revision = typeof record?.revision === 'number' ? record.revision : Number.NaN

  // Malformed frame: consumed (nothing else may claim the type), but a
  // half-named session has no partial to refresh and no fence to move.
  if (!sessionId || !Number.isFinite(revision)) {
    return true
  }

  void consumeSessionChanged(registryBackendScopeKey(event.connectionId ?? null, event.profile ?? null), sessionId, revision)

  return true
}
