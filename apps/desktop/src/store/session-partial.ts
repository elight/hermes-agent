import type { ProfileScope } from '@/api/client'
import { getSession } from '@/api/sessions'
import type { SessionInfo } from '@/types/hermes'

import {
  $cronSessions,
  $messagingSessions,
  $sessions,
  $unlistedSessionOwnerRows,
  sessionMatchesStoredId,
  setCronSessions,
  setMessagingSessions,
  setSessions,
  setUnlistedSessionOwnerRows
} from './session'
import { tombstoneRowIds, tombstoneSessions } from './session-removal'
import { $archivedSessions } from './sidebar-archive'

// ── per-session partial refresh (`session.changed` consumer) ────────────────
// Evan's ruling (t_b7739a48 / t_9e1408ca), the client half of the tombstone
// fan-out that server PR #444 shipped: the gateway pushes one
// `session.changed {session_id, revision}` per affected session on every
// session-list mutation. On that event for X:
//
//   1. refresh ONLY X's partial — the one sidebar row the conversation already
//      occupies, via the existing single-session GET. The full-list fetch is
//      BANNED from this path: it is exactly what re-bakes ghost rows from a
//      pre-delete snapshot (t_1226f761's race).
//   2. a deleted session's partial resolves to NOTHING — drop the row. Row
//      removal is the whole update: no re-bake, no re-insert. This module never
//      inserts a row (row existence belongs to the list fetches), so nothing
//      here can ever resurrect a dropped row.
//   3. the full-list refresh stays the connect/resync mechanism, driven by the
//      pre-existing `sessions.changed` (plural) tick — unchanged here.
//   4. TTL/bounded-staleness backstops stay the fallback for lost events; this
//      path is primary convergence, never they.
//   5. revision fence: last-seen revision per (backend scope, session id).
//      Revisions are the profile's deltas-DB tombstone revisions — monotonic
//      per profile — so an older event, or a read issued for an older event
//      that lands after a newer one, is dropped rather than applied.
//
// Design note (PE-reviewed): a partial resolves three ways and only the middle
// one mutates. "Resolves empty" means the by-id GET 404s with the store's
// own 'Session not found' detail — a tombstone. Every other throw (network
// flap, 5xx, an unrouted-path 404, the headless-web-disabled 404) is a FAILED
// read: keep the row, keep the fence. A network error is not a tombstone.

/** Resolution of one per-session partial read. */
type PartialResolution = { kind: 'failed' } | { kind: 'gone' } | { kind: 'row'; row: SessionInfo }

/** Last-seen revision per `${scopeKey}\u0000${sessionId}` (law 5). */
const lastSeenRevisions = new Map<string, number>()
/** Latest revision still awaiting a read per the same key (single-flight
 *  coalescing: bursts collapse to one trailing read, never parallel reads). */
const wantedRevisions = new Map<string, number>()
/** Keys with a drain loop running; a new event for a draining key just moves
 *  `wantedRevisions` and the running loop re-reads. */
const draining = new Set<string>()

/** Test seam: forget every fence/pending state. Production never calls it —
 *  fences are SAFE to keep across reconnects (revisions are persistent and
 *  monotonic per profile, and a dropped row's fence must outlive the row so
 *  late events cannot even trigger a re-read for it). */
export function resetSessionPartials(): void {
  lastSeenRevisions.clear()
  wantedRevisions.clear()
  draining.clear()
}

/** The by-id GET answers 404 detail 'Session not found' once the row has left
 *  the store (hermes_cli/web_routers/sessions.py `_NOT_FOUND`, wrapped as
 *  'Error 404: {…}' through the IPC bridge). That exact signature — and only
 *  it — is a tombstone. A route-less bare 'Not Found' or the headless-web 404
 *  never matches (they are retryable conditions, per gateway-rpc's doctrine). */
function isSessionGoneError(error: unknown): boolean {
  return /session not found/i.test(error instanceof Error ? error.message : String(error))
}

/** The sidebar-visible slices: every list a session.changed row can occupy. */
function visibleSlices(): SessionInfo[][] {
  return [$sessions.get(), $cronSessions.get(), $messagingSessions.get(), $archivedSessions.get()]
}

/** True when the conversation already occupies a visible sidebar row — the
 *  ONLY condition under which a `session.changed` earns a read. A session no
 *  slice holds has no partial to refresh: its arrival is the connect/resync
 *  full-list fetch's business (law 3), and spending a read on it would let
 *  every foreign profile's churn fan-out bill this window an HTTP round-trip. */
function isRowVisible(sessionId: string): boolean {
  return visibleSlices().some(rows => rows.some(row => sessionMatchesStoredId(row, sessionId)))
}

/** Read scope from the row's own provenance stamps: a row served by a
 *  registered secondary source must be re-read from THAT source's profile
 *  (the same owner-pinning contract `getSession` enforces internally). */
function rowReadScope(sessionId: string): ProfileScope {
  for (const rows of visibleSlices()) {
    const row = rows.find(candidate => sessionMatchesStoredId(candidate, sessionId))

    if (row) {
      const connectionId = row.connection_id?.trim()
      const profile = row.profile?.trim()

      return connectionId ? { connectionId, profile: profile || null } : profile || undefined
    }
  }

  return undefined
}

/** Shallow equality so a per-turn refresh whose facts did not actually move
 *  keeps the slice (and every derived projection) reference-stable. */
function sameRow(a: SessionInfo, b: SessionInfo): boolean {
  const aKeys = Object.keys(a)

  if (aKeys.length !== Object.keys(b).length) {
    return false
  }

  // `SessionInfo` is an interface (no index signature), so the value view
  // must go through `unknown`; the casts erase, runtime is unchanged.
  const aValues = a as unknown as Record<string, unknown>
  const bValues = b as unknown as Record<string, unknown>

  return aKeys.every(key => aValues[key] === bValues[key])
}

/** Build the slice patch that applies one resolved partial to the row(s) the
 *  conversation already occupies (lineage-aware via `sessionMatchesStoredId`,
 *  the same matching `applySessionTitle` uses). Never inserts: a partial
 *  updates what exists. Reference-stable per slice when nothing matched or the
 *  merged row equals the current one. */
function makeRowPatch(sessionId: string, next: SessionInfo): (rows: SessionInfo[]) => SessionInfo[] {
  return rows => {
    let changed = false

    const mapped = rows.map(row => {
      if (!sessionMatchesStoredId(row, sessionId)) {
        return row
      }

      const merged: SessionInfo = {
        ...row,
        ...next,
        // The by-id row is store data; the client provenance stamps the list
        // fetch added must survive it, or a row owned by a secondary source
        // loses its owner and a later resume dials the ambient backend
        // (#94724's ownership contract). Restored conditionally: re-adding a
        // key the current row never had would churn the reference even when
        // nothing moved.
        ...(next.connection_id === undefined && row.connection_id
          ? { connection_id: row.connection_id }
          : {}),
        ...(next.profile === undefined && row.profile ? { profile: row.profile } : {})
      }

      if (sameRow(merged, row)) {
        return row
      }

      changed = true

      return merged
    })

    return changed ? mapped : rows
  }
}

/** Apply a resolved partial to every slice. */
function patchSessionRows(sessionId: string, next: SessionInfo): void {
  const patch = makeRowPatch(sessionId, next)

  setSessions(patch)
  setCronSessions(patch)
  setMessagingSessions(patch)
  setUnlistedSessionOwnerRows(patch)
  $archivedSessions.set(patch($archivedSessions.get()))
}

/** Arm the removal registry over the row's full id family.
 *
 *  The tombstone is not decoration — it is what makes "no re-bake" true rather
 *  than aspirational. A coalesced `sessions.changed` full-list page READ before
 *  the remote delete can publish AFTER this drop, and the list publish paths
 *  (`dropTombstoned` / `dropRemovalRaced` in use-session-list-actions) are the
 *  only thing that rejects its doomed rows — the same rails a LOCAL delete
 *  rides (use-session-actions). It also strips the row from the project-tree
 *  overlay so grouped and flat views drop it in lockstep. No
 *  `beginSessionMutation` pin: this removal has no local RPC to protect. */
function tombstoneRemovedRow(sessionId: string): void {
  const doomed = new Set<string>([sessionId])

  for (const rows of visibleSlices()) {
    for (const row of rows) {
      if (sessionMatchesStoredId(row, sessionId)) {
        for (const id of tombstoneRowIds(row)) {
          doomed.add(id)
        }
      }
    }
  }

  tombstoneSessions([...doomed])
}

function filterRowOut(rows: SessionInfo[], sessionId: string): SessionInfo[] {
  const kept = rows.filter(row => !sessionMatchesStoredId(row, sessionId))

  return kept.length === rows.length ? rows : kept
}

/** The whole update for a resolved-empty partial (delete): tombstone the id
 *  family, then drop every row the conversation occupies, in every slice —
 *  including the archived view (a delete kills an archived row too, same as
 *  the local delete transition). This module never inserts, so nothing here
 *  can resurrect the row; the tombstone covers the in-flight-page race. */
function retireSessionRow(sessionId: string): void {
  tombstoneRemovedRow(sessionId)

  setSessions(prev => filterRowOut(prev, sessionId))
  setCronSessions(prev => filterRowOut(prev, sessionId))
  setMessagingSessions(prev => filterRowOut(prev, sessionId))
  setUnlistedSessionOwnerRows(prev => filterRowOut(prev, sessionId))
  $archivedSessions.set(filterRowOut($archivedSessions.get(), sessionId))
}

/** A resolved row that reports `archived: true` (remote archive): leave the
 *  same state a LOCAL archive leaves (use-session-actions) — out of every
 *  archived-excluding slice, id tombstoned, and the archived view keeps the
 *  row patched to its new facts (that list reloads its own capped query on
 *  demand, so membership there self-heals). Remote UNarchive later re-enters
 *  through the next list refresh once the tree prune releases the tombstone —
 *  the bounded staleness a cross-window local archive already carries. */
function archiveSessionRow(sessionId: string, next: SessionInfo): void {
  const listed = [
    ...$sessions.get(),
    ...$cronSessions.get(),
    ...$messagingSessions.get(),
    ...$unlistedSessionOwnerRows.get()
  ].some(row => sessionMatchesStoredId(row, sessionId))

  if (listed) {
    tombstoneRemovedRow(sessionId)
  }

  setSessions(prev => filterRowOut(prev, sessionId))
  setCronSessions(prev => filterRowOut(prev, sessionId))
  setMessagingSessions(prev => filterRowOut(prev, sessionId))
  setUnlistedSessionOwnerRows(prev => filterRowOut(prev, sessionId))
  $archivedSessions.set(makeRowPatch(sessionId, next)($archivedSessions.get()))
}

/** One read + its fenced apply. The apply is dropped when a newer event moved
 *  the fence while the read was in flight — that result may carry facts older
 *  than the last seen revision (law 5) — and the drain loop re-reads at the
 *  newest fence instead. */
async function readAndApplyPartial(key: string, sessionId: string, revision: number): Promise<void> {
  let resolution: PartialResolution

  try {
    resolution = { kind: 'row', row: await getSession(sessionId, rowReadScope(sessionId)) }
  } catch (error) {
    resolution = isSessionGoneError(error) ? { kind: 'gone' } : { kind: 'failed' }
  }

  if ((lastSeenRevisions.get(key) ?? revision) > revision) {
    return
  }

  if (resolution.kind === 'gone') {
    retireSessionRow(sessionId)
  } else if (resolution.kind === 'row') {
    if (resolution.row.archived) {
      archiveSessionRow(sessionId, resolution.row)
    } else {
      patchSessionRows(sessionId, resolution.row)
    }
  }
  // 'failed': keep the row, keep the fence. Recovery is the next event for the
  // session, the plural-tick list refresh, or a resync — never a guess here.
}

/**
 * Consume one `session.changed {session_id, revision}` for one session.
 *
 * `scopeKey` is the emitting backend's scope (`registryBackendScopeKey`):
 * revisions are monotonic per profile PER GATEWAY, so two connections naming
 * the same profile must not share a fence. Returns once every read this event
 * triggered has been applied — callers may fire-and-forget; tests await.
 */
export async function consumeSessionChanged(scopeKey: string, sessionId: string, revision: number): Promise<void> {
  const id = sessionId.trim()

  if (!id || !Number.isFinite(revision)) {
    return
  }

  const key = `${scopeKey}\u0000${id}`
  const seen = lastSeenRevisions.get(key)

  // Law 5 at the event gate: an older event names facts this client already
  // superseded — it may not even trigger a read (a read could re-apply them).
  if (seen !== undefined && revision < seen) {
    return
  }

  if (seen === undefined || revision > seen) {
    lastSeenRevisions.set(key, revision)
  }

  const wanted = wantedRevisions.get(key)

  wantedRevisions.set(key, wanted === undefined || revision > wanted ? revision : wanted)

  if (draining.has(key)) {
    // The running loop re-reads at the newest wanted revision.
    return
  }

  draining.add(key)

  try {
    while (wantedRevisions.has(key)) {
      const target = wantedRevisions.get(key) as number

      wantedRevisions.delete(key)

      if (!isRowVisible(id)) {
        continue
      }

      await readAndApplyPartial(key, id, target)
    }
  } finally {
    draining.delete(key)
  }
}
