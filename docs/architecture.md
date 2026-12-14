# Architecture

```text
      operator (manual login + MFA)       saved session (macOS Keychain, sessionstore.py)
                         |                     |  reuse until the portal rejects it (session.py)
                         v                     v
  +---------------- browser.py (PlaywrightPortal) ----------------+
  | visible Chromium, non-persistent context (empty or saved)     |
  | waits for the portal's own GET my-claims (200)  -> index body |
  | copies Authorization / X-Client* headers -> SessionSecrets    |
  | GET claim-details via context.request or in-page fetch        |
  +-------------------------------+-------------------------------+
                                  | PortalSession protocol (portal.py)
                                  v
  collector.py  index -> validate -> enumerate -> sequential details (paced, bounded retries)
       |   per response: archive.py write file (atomic, read-only)
       |                 then ONE SQLite transaction: raw_responses + observation + version + services + changes
       v
  (opt-in) predecessor probe, same login session, own fetch path and counters (issue 0002)
       |
       v
  close session -> finalize: counts -> manifest.py -> verify.py -> index membership changes -> run status
       |
       v
  linker.py (derived, after status is written; failure audited, never changes the result)
       |
       v
  snapshot.py (optional)  closed copy -> snapshot_dir (e.g. Dropbox case folder)
```

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | settings: CLI > `BCBSMA_ARCHIVE` > `<archive>/config.toml` > defaults |
| `portal.py` | `PortalSession` protocol, `HttpResult`, endpoint constants, response-header allowlist |
| `browser.py` | Playwright implementation of `PortalSession`; GUI detection; operator notification |
| `credentials.py` | in-memory `SessionSecrets`; secret scrubbing for any text that might be printed or stored |
| `collector.py` | the capture pipeline, pacing, retry/backoff, 401/403/429 handling, resume, finalize |
| `archive.py` | filesystem layout, atomic no-clobber writes, quarantine (move, never delete) |
| `db.py`, `migrations.py` | connection pragmas (WAL, `synchronous=FULL`, foreign keys); forward-only migrations |
| `repository.py` | all SQL writes and core reads; version creation; field-level change recording |
| `models.py` | tolerant normalization of index/detail JSON; exact decimal money |
| `hashing.py` | raw SHA-256, canonical JSON (`jcs-like-v1`) and its SHA-256, Decimal JSON parsing |
| `diff.py` | recursive JSON diff; conservative service-line matching with explicit ambiguity |
| `manifest.py` | per-run manifest files, hashes recorded in `run_manifests` |
| `verify.py` | integrity checks and orphan/temp-file detection (read-only) |
| `reports.py`, `export.py` | historical queries; CSV/JSON exports |
| `snapshot.py` | point-in-time snapshot publishing for a synced folder |
| `linker.py` | reprocessing links across claim numbers (derived tables; `relink`) |
| `visibility.py` | index snapshots, comparability, per-claim visibility (derived), recheck targets |
| `documents.py` | EOB/SHP listing and document evidence: content-addressed storage, strict decoding, ingest of discovery sessions |
| `authorizations.py` | Authorizations & Referrals listing and medical decision letters: parse, record, letter targets, history and changes |
| `retention.py` | candidate retention boundaries, observed bracket, document gaps |
| `discovery.py` | `discover-documents`: passive, sanitized record of the portal's own traffic while the operator browses |
| `doctor.py`, `cli.py`, `lock.py` | health checks; command line; exclusive archive lock |

## Design decisions

- **Evidence first.** Bytes are written to disk before parsing results are stored, and are stored even when they
  fail to parse or validate. Parsing failures never prevent preservation.
- **The seam.** The collector knows nothing about Playwright. Tests run the whole pipeline against a scripted
  `FakePortal`; the Playwright adapter is tested separately against a local mock portal.
- **Sequential acquisition.** One claim-detail request at a time, paced, so the tool never generates load beyond
  what a person clicking through the portal would.
- **Append-only evidence.** SQLite triggers reject `UPDATE`/`DELETE` on every evidence table. Only `capture_runs` and `capture_segments`
  (status bookkeeping) is mutable.
- **Scopes.** A run records an operator-chosen scope label. Claim identity is `(scope, claim_number)`: version
  histories, changes and index membership are never shared or compared across scopes, so a filtered or per-member
  view is never read as account-wide completeness. Use one scope per MyBlue login (for example one per spouse);
  one archive and one snapshot folder still hold the whole case.
- **Members.** Who a claim belongs to is read from the captured index entries (`member.name`,
  `member.displayType`) at report time, by `reports.members` and `reports.with_member`. Reports, exports and
  snapshots show it next to the scope. No table stores it, so it applies to every run already captured.
- **Segments.** Each login session within a run is recorded separately, so a resumed run is never presented as a
  simultaneous snapshot.
- **WebKit/Firefox.** `--browser webkit` uses the same adapter. It has not been tried against the portal. Playwright
  cannot attach to an existing Safari session; it always launches its own browser.
