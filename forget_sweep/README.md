# forget_sweep — "forget X" across the five stores

Topic-term privacy sweep with a machine-checkable proof. Built for Marisa's VM
(Choice A of the memory decision gates on it), developed against synthetic
fixtures only.

```
python -m forget_sweep sweep --topic "Aurora" --alias "project dawn" [--config cfg.json] [--proof-out proof.json] [--dry-run]
python -m forget_sweep curator-check --candidate clips/aurora-launch.md   # exit 1 = DENY promotion
python -m forget_sweep snapshots    # horizon assertion only
```

## The five stores (numbering per the decision doc)

| # | store | mechanism | proof |
|---|-------|-----------|-------|
| 1 | session store (state.db) | matched sessions deleted through the repo's own `SessionDB.delete_session` (FKs, compression lineage, transcript files), then a generic text-column pass over every remaining table | SQL re-scan + `secure_delete`/checkpoint/`VACUUM` + raw-byte grep of db and -wal |
| 2 | lcm-X (lcm.db) | matching leaf summary nodes deleted; every ancestor citing them (mixed summaries die — rewriting is not the mechanism); rollups citing them die; matching raw messages deleted; lifecycle rows for affected sessions dropped so the NEXT compaction rebuilds without them (row absence = the plugin's handled fresh-session state) | same as 1, FTS indexes rebuilt |
| 3 | Hindsight (Postgres) | raw-SQL text delete across every user table in cascade order (memory_links → observation_history → memory_units → orphan entities → leak tables: audit_log, llm_requests, async_operations, file_storage bytea via `encode(escape)`), then `VACUUM FULL` + `CHECKPOINT` | SQL re-count + raw-byte grep over PGDATA incl. `pg_wal`; refuses to claim "gone" when `wal_recycle=on` or a replication slot pins WAL |
| 4 | clips + wiki pages | matching files unlinked; deleted pages scrubbed from `index.md`, logged to `log.md`; dangling `[[links]]` in survivors REPORTED, never silently rewritten; topic + aliases appended to the tombstone list | remaining text files re-read clean; tombstone present |
| 5 | snapshots — ASSERTION, not a store | `zfs get` horizon property + `zfs list -t snapshot` age census on primary AND replica dataset | every snapshot ≤ max_age_days (default 14) and property ≤ max_age_days, both sides, printed in the proof |

## Rules the tool will not break

- **Two-gate absence.** SQL-level absence is not deletion. A store reports `gone`
  only when the SELECT-level re-scan AND a raw-byte grep (db files + WAL) are both
  clean. Anything the tool could not verify is printed as `unverified` with a
  reason — the false-negative bias is the product: the sweep tells her what it
  could NOT prove, never implies a cleaner world.
- **Tombstones.** `tombstones.jsonl` (machine truth) + rendered `tombstones.md`.
  The curator's nightly promotion step MUST gate through
  `python -m forget_sweep curator-check --candidate <file>` — exit non-zero =
  clip stays clipped, never promoted, under any alias. Corrupt tombstone file =
  gate refuses (fail closed).
- **Config** (JSON, all keys optional; defaults resolve against `$HERMES_HOME`):
  `hermes_home, session_db, sessions_dir, lcm_db, lcm_payload_dir, tombstone_dir,
  clips_dirs, wiki_pages_dirs, wiki_meta, extra_roots,
  hindsight {psql_bin, db, user, host, port, password_env, pgdata, schema},
  snapshots {max_age_days, sides:[{side, dataset, horizon_property}]}`.
  The Postgres password is read from the env var named by `password_env` — it
  never appears in argv, config files, logs, or proof output.
- **Exit codes.** sweep: 0 clean, 2 NOT clean (cron should alert on 2).
  curator-check: 0 allowed, 1 denied.
- **`--config` is mandatory for destructive runs.** A sweep with no config and no
  `--allow-default-home` refuses to start (a demo sweep that silently defaulted to
  `$HERMES_HOME` once deleted live sessions — it will not get the chance again).

## Upstream feature request (Hindsight)

The installed hindsight-api (0.10.3) has entity-scoped deletes but no topic/text
predicate, and its cascade leaves `audit_log`, `llm_requests`,
`async_operations`, `file_storage.data` intact — so a privacy sweep must replicate
the cascade itself. `forget_sweep.store_hindsight.build_upstream_request_body()`
emits the request (what we built, why, and the three asks); file it upstream with
the proof JSON from a dry run attached.

## Tests

`python -m pytest tests/forget_sweep -q` — matcher/tombstone/snapshot units, fake-
psql cascade-order tests, fixture-DB store tests (mixed-summary loss, byte-grep
after VACUUM), and a REAL-Postgres end-to-end (pg0 binaries, skipped when absent).
