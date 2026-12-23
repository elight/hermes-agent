import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/types/hermes'

import {
  $cronSessions,
  $messagingSessions,
  $sessions,
  $unlistedSessionOwnerRows,
  setCronSessions,
  setSessions
} from './session'
import { consumeSessionChanged, resetSessionPartials } from './session-partial'
import { $removedSessionIds, untombstoneSessions } from './session-removal'
import { $archivedSessions } from './sidebar-archive'

// The per-session read the sidebar already owns, plus every list-fetch entry
// point: the law under test is "one by-id read, ZERO list fetches on this
// signal", so the list functions are spied too and asserted untouched.
const getSession = vi.hoisted(() => vi.fn())
const listSessions = vi.hoisted(() => vi.fn())
const listAllProfileSessions = vi.hoisted(() => vi.fn())
const listSidebarSessions = vi.hoisted(() => vi.fn())

vi.mock('@/api/sessions', () => ({
  getSession,
  listSessions,
  listAllProfileSessions,
  listSidebarSessions
}))

const row = (id: string, overrides: Partial<SessionInfo> = {}): SessionInfo =>
  ({
    id,
    input_tokens: 0,
    output_tokens: 0,
    message_count: 1,
    started_at: 1,
    last_active: 1,
    source: 'desktop',
    title: `Old ${id}`,
    tool_call_count: 0,
    ...overrides
  }) as SessionInfo

/** The exact error the bridge wraps around the detail GET's 404 once the row
 *  has left the store — the tombstone signature. */
const notFound = () =>
  new Error("Error invoking remote method 'hermes:api': Error: 404: {\"detail\":\"Session not found\"}")

const deferred = <T>() => {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void

  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })

  return { promise, resolve, reject }
}

beforeEach(() => {
  resetSessionPartials()
  $sessions.set([])
  $cronSessions.set([])
  $messagingSessions.set([])
  $unlistedSessionOwnerRows.set([])
  $archivedSessions.set([])
  // Release every tombstone through the registry's own transition so the
  // generation bookkeeping stays consistent for the next test.
  untombstoneSessions([...$removedSessionIds.get()])
  getSession.mockReset()
  listSessions.mockReset()
  listAllProfileSessions.mockReset()
  listSidebarSessions.mockReset()
})

describe('session.changed partial refresh', () => {
  it('reads exactly the named session once, never the list', async () => {
    const x = row('X')
    const y = row('Y')

    setSessions([x, y])
    getSession.mockResolvedValue(row('X', { title: 'Renamed by another window', message_count: 9 }))

    await consumeSessionChanged('default', 'X', 7)

    expect(getSession).toHaveBeenCalledTimes(1)
    expect(getSession).toHaveBeenCalledWith('X', undefined)
    expect(listSessions).not.toHaveBeenCalled()
    expect(listAllProfileSessions).not.toHaveBeenCalled()
    expect(listSidebarSessions).not.toHaveBeenCalled()

    const [firstRow, secondRow] = $sessions.get()

    expect(firstRow.title).toBe('Renamed by another window')
    expect(firstRow.message_count).toBe(9)
    // The untouched neighbour keeps its exact object identity: a partial never
    // churns rows it does not name.
    expect(secondRow).toBe(y)
  })

  it('routes the read through the row’s owner stamps', async () => {
    const tagged = row('X', { connection_id: 'conn-b', profile: 'b' })

    setSessions([tagged])
    getSession.mockResolvedValue(row('X', { title: 'Fresh', connection_id: 'conn-b', profile: 'b' }))

    await consumeSessionChanged('default', 'X', 1)

    expect(getSession).toHaveBeenCalledWith('X', { connectionId: 'conn-b', profile: 'b' })
  })

  it('keeps owner provenance stamps the by-id row omits', async () => {
    const tagged = row('X', { connection_id: 'conn-b', profile: 'b' })

    setSessions([tagged])
    // A bare store row: no client stamps. The merge must not erase them.
    getSession.mockResolvedValue(row('X', { title: 'Fresh' }))

    await consumeSessionChanged('default', 'X', 1)

    expect($sessions.get()[0]).toMatchObject({ connection_id: 'conn-b', profile: 'b', title: 'Fresh' })
  })

  it('drops the row everywhere and arms the removal registry when it resolves empty', async () => {
    const live = row('X', { _lineage_ids: ['mid'], _lineage_root_id: 'root-X' })

    setSessions([live, row('Other')])
    setCronSessions([row('X', { id: 'X', source: 'cron' })])
    getSession.mockRejectedValue(notFound())

    await consumeSessionChanged('default', 'X', 3)

    expect($sessions.get().map(s => s.id)).toEqual(['Other'])
    expect($cronSessions.get()).toEqual([])
    // The whole id family is tombstoned so in-flight pre-delete pages (and the
    // project tree overlay) reject the doomed row — law 2: no re-bake.
    expect([...$removedSessionIds.get()].sort()).toEqual(['X', 'mid', 'root-X'])
  })

  it('nothing re-inserts a dropped row: a later event for the dead id performs no read', async () => {
    setSessions([row('X')])
    getSession.mockRejectedValue(notFound())

    await consumeSessionChanged('default', 'X', 1)

    expect($sessions.get()).toEqual([])
    expect(getSession).toHaveBeenCalledTimes(1)

    // A duplicate/replayed event and even a NEWER one can only re-read rows
    // that still exist; with no row there is no partial and nothing to insert.
    await consumeSessionChanged('default', 'X', 1)
    await consumeSessionChanged('default', 'X', 2)

    expect(getSession).toHaveBeenCalledTimes(1)
    expect($sessions.get()).toEqual([])
  })

  it('drops an event whose revision predates the fence without reading', async () => {
    setSessions([row('X')])
    getSession.mockResolvedValue(row('X', { title: 'Newer' }))

    await consumeSessionChanged('default', 'X', 9)
    await consumeSessionChanged('default', 'X', 8)

    expect(getSession).toHaveBeenCalledTimes(1)
    expect($sessions.get()[0].title).toBe('Newer')
  })

  it('discards an in-flight refresh superseded mid-read and re-reads at the newest fence', async () => {
    setSessions([row('X')])

    const first = deferred<SessionInfo>()
    const second = deferred<SessionInfo>()

    getSession.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)

    const seenTitles: (string | null)[] = []
    const unsubscribe = $sessions.subscribe(rows => seenTitles.push(...rows.map(r => r.title)))

    const drained = consumeSessionChanged('default', 'X', 5)

    // A newer event lands while the first read is still in flight.
    await consumeSessionChanged('default', 'X', 6)
    first.resolve(row('X', { title: 'facts-of-rev-5' }))
    // The loop re-reads at rev 6 and waits on this one; resolving both up
    // front keeps the drain from deadlocking on the second read.
    second.resolve(row('X', { title: 'facts-of-rev-6' }))
    await drained
    await Promise.resolve()
    unsubscribe()

    // The rev-5 result may carry facts older than the last seen revision: it
    // is never applied. Only the read at the newest fence paints.
    expect(getSession).toHaveBeenCalledTimes(2)
    expect(seenTitles).not.toContain('facts-of-rev-5')
    expect($sessions.get()[0].title).toBe('facts-of-rev-6')
  })

  it('a failed read keeps the row and keeps the fence (a network error is not a tombstone)', async () => {
    const live = row('X')

    setSessions([live])
    getSession.mockRejectedValue(new Error('ECONNRESET: socket hang up'))

    await consumeSessionChanged('default', 'X', 3)

    expect($sessions.get()[0]).toBe(live)
    expect($removedSessionIds.get().size).toBe(0)

    // The fence survived the failure: an older event is still refused…
    await consumeSessionChanged('default', 'X', 2)

    expect(getSession).toHaveBeenCalledTimes(1)

    // …while a newer event gets a fresh attempt (retry belongs to later
    // events, the plural tick, and resync — never to guessing here).
    getSession.mockResolvedValue(row('X', { title: 'Recovered' }))

    await consumeSessionChanged('default', 'X', 4)

    expect(getSession).toHaveBeenCalledTimes(2)
    expect($sessions.get()[0].title).toBe('Recovered')
  })

  it('performs no read and no insert for a session no slice holds', async () => {
    const before = $sessions.get()

    getSession.mockResolvedValue(row('Ghost', { title: 'Created elsewhere' }))

    await consumeSessionChanged('default', 'Ghost', 11)

    expect(getSession).not.toHaveBeenCalled()
    expect($sessions.get()).toBe(before)
    expect($sessions.get()).toEqual([])
    expect(listSidebarSessions).not.toHaveBeenCalled()
  })

  it('applies a remote archive like a local one: out of the excluding slices, tombstoned, kept patched in the archived view', async () => {
    const live = row('X')
    const archivedView = row('X', { archived: true, title: 'Old X' })

    setSessions([live, row('Keep')])
    $archivedSessions.set([archivedView])
    getSession.mockResolvedValue(row('X', { archived: true, title: 'Archived remotely' }))

    await consumeSessionChanged('default', 'X', 2)

    expect($sessions.get().map(s => s.id)).toEqual(['Keep'])
    expect([...$removedSessionIds.get()]).toContain('X')
    // The archived view keeps the row — it belongs there — with fresh facts.
    expect($archivedSessions.get()[0]).toMatchObject({ archived: true, title: 'Archived remotely' })
  })

  it('stays reference-stable when the refresh changes nothing', async () => {
    const live = row('X')

    setSessions([live])
    getSession.mockResolvedValue({ ...live })

    await consumeSessionChanged('default', 'X', 5)

    expect(getSession).toHaveBeenCalledTimes(1)
    expect($sessions.get()[0]).toBe(live)
  })

  it('reads a row that only the archived view holds and retires it when it resolves empty', async () => {
    const archivedView = row('X', { archived: true })

    $archivedSessions.set([archivedView, row('Z', { archived: true, id: 'Z' })])
    getSession.mockRejectedValue(notFound())

    await consumeSessionChanged('default', 'X', 4)

    expect(getSession).toHaveBeenCalledTimes(1)
    expect($archivedSessions.get().map(s => s.id)).toEqual(['Z'])
  })

  it('coalesces a burst during one read into a single trailing refresh', async () => {
    setSessions([row('X')])

    const first = deferred<SessionInfo>()

    getSession.mockReturnValueOnce(first.promise).mockResolvedValue(row('X', { title: 'Final' }))

    const drained = consumeSessionChanged('default', 'X', 1)

    // Three more mutations while the first read is in flight.
    await Promise.all([
      consumeSessionChanged('default', 'X', 2),
      consumeSessionChanged('default', 'X', 3),
      consumeSessionChanged('default', 'X', 4)
    ])

    first.resolve(row('X', { title: 'superseded' }))
    await drained

    expect(getSession).toHaveBeenCalledTimes(2)
    expect($sessions.get()[0].title).toBe('Final')
  })

  it('fences per backend scope: two gateways naming one profile keep independent counters', async () => {
    setSessions([row('X')])
    getSession.mockResolvedValue(row('X', { title: 'From B' }))

    await consumeSessionChanged('conn:B::default', 'X', 10)

    // The same revision space is untouched by a different gateway's low rev.
    await consumeSessionChanged('default', 'X', 2)

    expect(getSession).toHaveBeenCalledTimes(2)
  })

  it('ignores malformed frames without moving the fence', async () => {
    setSessions([row('X')])
    getSession.mockResolvedValue(row('X', { title: 'Should not matter' }))

    await consumeSessionChanged('default', '  ', 1)
    await consumeSessionChanged('default', 'X', Number.NaN)

    expect(getSession).not.toHaveBeenCalled()

    // The fence was never moved, so the first well-formed event still reads.
    await consumeSessionChanged('default', 'X', 1)

    expect(getSession).toHaveBeenCalledTimes(1)
  })

  it('matches the event id against any lineage name the row answers to', async () => {
    const tip = row('tip-2', { _lineage_root_id: 'root-1' })

    setSessions([tip])
    getSession.mockRejectedValue(notFound())

    // The tombstone names the ROOT; the row carries the tip id.
    await consumeSessionChanged('default', 'root-1', 1)

    expect(getSession).toHaveBeenCalledWith('root-1', undefined)
    expect($sessions.get()).toEqual([])
    expect([...$removedSessionIds.get()].sort()).toEqual(['root-1', 'tip-2'])
  })
})
