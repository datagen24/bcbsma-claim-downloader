# Interrupted runs and archive recovery

## Run states

| Status | Meaning | Resumable |
|---|---|---|
| `running` | in progress, or the process died (power loss, kill) | yes |
| `complete` | every expected claim captured and verified | no |
| `incomplete` | finished, but claims failed, a `--limit` applied, or verification failed | yes |
| `interrupted` | stopped: 401, repeated 403, persistent 429, login not completed, Ctrl-C, unexpected error | yes |
| `failed` | index missing or invalid, so there was nothing to enumerate | yes |

No run is ever deleted. `bcbsma history` shows every run with its error summary.

## Resuming

```bash
bcbsma capture --resume <run-id>          # same scope as the original run (add --scope if not "default")
```

Resume:

1. Takes the archive lock, marks the run `running` and opens a new acquisition segment (`resume`).
2. Moves any file under the run directory with no database record (an orphan from a crash between the file write and
   the database commit), and any leftover `.…tmp-…` file, into `captures/<run>/quarantine/`. It records an
   `file_quarantined` audit event. Nothing is deleted.
3. Asks you to log in again.
4. Uses the run's **original** index as the expected set. A newly observed index body is preserved as supplementary
   evidence but does not change the set.
5. Requests only claims with no successful observation in this run, so nothing is duplicated.
6. Writes a new manifest (`manifest.2.json`, …), verifies, and sets the final status.

An orphan is not imported as evidence, because its HTTP metadata and timing were never committed. The claim is
fetched again, and the orphan stays in quarantine for inspection.

## Crash safety

Per response: the file is written to a temporary name and fsynced, then published with a no-clobber link and fsynced.
After that, one SQLite transaction stores the raw row, observation, version, services and changes. A crash at any
point leaves either:

- nothing (crash before publication; perhaps a temp file), or
- a published file with no database row (an orphan), or
- both file and complete rows.

Partial database rows cannot occur. `bcbsma verify` reports orphans and temp files; resume quarantines them.

## Backups and upgrades

- Every schema upgrade of an existing archive is preceded by a backup
  `backups/archive-<UTC>-pre-upgrade-schema<N>-to-<M>.sqlite3` (consistent SQLite online backup, integrity-checked,
  read-only, with a `.sha256` file). If the backup cannot be made, the upgrade does not run. A migration that
  fails rolls back and leaves the archive at its old schema; the backup remains.
- `bcbsma backup [--output-dir DIR]` makes one on demand. Backups contain the database only (every response body is
  in it as a BLOB); the files under `captures/` never change after writing and are covered by snapshots.
- To restore: stop any `bcbsma` process, move the current `archive.sqlite3` (and any `-wal`/`-shm`) aside,
  copy the backup to `archive.sqlite3`, `chmod 600` it, and run `bcbsma verify --all`. Files captured after the
  backup was taken will be reported as orphans; keep them.
- `bcbsma upgrade --dry-run` rehearses an upgrade on a scratch copy (deleted afterwards) and lists every migration,
  every derived link that would be added, removed or changed, and confirms that no evidence row changes.
- `bcbsma verify-snapshot --all` verifies every snapshot in `snapshot_dir` regardless of the version that made it,
  and reports each one's generator and schema; a leftover `.partial` folder is reported as a failed snapshot.


Backups copy the database only. Document bytes under `documents/` (schema 8), like the files under `captures/`, are
written once, read-only, and checked by `bcbsma verify --all` against the hashes in the database; each document file is
copied into one snapshot and referenced by hash from later ones.

## Other repairs

- **`verify` reports `file_hash_mismatch` or `missing_file`.** The database BLOB is the second copy. Do not overwrite
  anything. Copy the original bytes out with
  `sqlite3 archive.sqlite3 "SELECT writefile('/tmp/x.json', body) FROM raw_responses WHERE archive_path = '…'"`,
  compare, and record what happened. If both copies disagree with the recorded hash, restore from a snapshot or a
  backup.
- **`orphan_capture_dir`.** A capture directory with no `capture_runs` row, for example from a database restored
  out of an older backup. Keep it, and compare it with snapshots.
- **Lock held (exit 14).** Another `bcbsma` process is running. The lock is released automatically when the process
  exits, even after a crash.
- **Schema too new.** The database was written by a newer version of the tool. Upgrade the tool; never downgrade the
  database.
- **Snapshot failed.** A `.<name>.partial-…` folder in `snapshot_dir` is a failed snapshot. Inspect it, then run
  `bcbsma snapshot --run <id>` to publish again.
