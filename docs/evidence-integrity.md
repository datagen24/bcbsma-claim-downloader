# Evidence integrity

## What is preserved

For every HTTP 200 response from `my-claims` or `claim-details`, the collector keeps:

1. the body bytes as a BLOB in `raw_responses.body`;
2. an identical file under `captures/<run>/…`, written atomically and set read-only (`0400`);
3. `raw_sha256` of those bytes, plus `canonical_sha256` when the body parses as JSON;
4. the UTC retrieval time, HTTP status, sanitized request metadata and allowlisted response headers.

Non-200 responses are preserved too, in a separate category (`failed_responses`, files under
`captures/<run>/failures/<claim>.http<status>.body`). They record access failures and error pages, and they never
produce claim observations or versions. If an error body echoed a session secret, the stored copy is redacted
and `original_sha256` keeps the hash of what was actually received.

This happens before validation, so a body that is not JSON, has the wrong claim number, or has an unexpected shape
is still preserved (and recorded as a validation issue). Identical responses on later captures are stored again as
new observations, never deduplicated away. The `my-claims` index is preserved on every run; extra index bodies seen
during a resume are kept as supplementary evidence.

## Byte fidelity: what the bytes are

Playwright's `Response.body()` and `APIResponse.body()` return the **decoded entity body**: the browser network
stack has already removed `Content-Encoding` (gzip, br). The archive therefore holds the JSON bytes the server
produced, as delivered to the browser, **not** the compressed wire bytes, TLS records or packets. Nothing in this
tool captures raw network traffic. Each manifest states this (`body_representation`).

## Two hashes

- `raw_sha256` detects any byte change, including whitespace and key order.
- `canonical_sha256` (`jcs-like-v1`): keys sorted by code point, no insignificant whitespace, numbers rendered from
  exact decimals (`1`, `1.0` and `1.00` all become `1`; `1.50` becomes `1.5`), strings unchanged. It is "JCS-like",
  not RFC 8785 JCS. The version tag is stored with every hash so a future rule change is detectable.

Reports distinguish: raw byte changes; canonical content changes (a new version); material changes (status,
financial, procedure, diagnosis, quantity, provider, member, date, message, identifier, service line); ordering-only
changes; and index-membership changes.

## Reprocessed claims (inferred links)

BCBSMA appears to reissue a reprocessed medical claim under a new number: the same first 13 digits (the base)
and a higher two-digit adjustment sequence, with the portal listing only the latest. After each capture the
linker records these families in derived tables and diffs each predecessor against its successor, so a reversed
denial shows up as one claim's history. Every link is labelled "linked by claim-number pattern (inferred)": it is
the archive's reading of the number format, not a statement by the portal, and it is not evidence in itself.
The evidence remains the archived responses for each number. `predecessor_unobserved` marks an adjusted number
whose earlier adjudication was never captured.

Each link carries two separate, machine-readable facts:

- `relationship_basis`: why the two numbers are linked. Today this is always `claim_number_pattern`: the
  relationship is **inferred**. Retrieving a record never confirms that BCBSMA treats two numbers as one
  adjudication chain; nothing in the archive states that.
- `retrieval_status`: how the earlier record was obtained: `predecessor_retrieved_from_index`,
  `predecessor_retrieved_by_probe` (requested by number, issue 0002), `predecessor_listed_not_retrieved` or
  `predecessor_not_retrieved`. This establishes that the record exists and what it said, nothing more.

Reports render them together, e.g. "predecessor retrieved by probe; relationship inferred", and describe a
`superseded` link as a "suspected supersession".

A link diff normally compares the predecessor as it stood at or before the run that first listed the successor.
When no such observation exists (a predecessor recovered later, typically by the probe), it uses the
predecessor's first observation. Such a comparison is flagged `retrospective_comparison`, and both observation
timestamps are recorded on the link and shown (`RETRO`) in `report reprocessed`: it is a reconstruction from a
record captured later, not a contemporaneous view.

Some adjustments are **reversals**: every amount, on the claim and on each service line, is the exact negation of
the previous adjudication. `report reprocessed` compares adjudication with adjudication by default, stepping over
reversal entries, so a reversal's negative amounts are never reported as a change in what is owed;
`--steps` shows every entry. A family whose latest entry is a reversal is never stepped over: it is reported as
"reversed, no re-adjudication", with the net amount after the reversal, in the report and in
`SNAPSHOT_STATUS.txt`. A reversal can only be recognised when the adjudication it reverses was captured; an
adjusted number with no captured predecessor is counted on the "earlier adjudication was never captured" line
instead. Reports display amounts with two decimals where that loses nothing; stored values
keep the API's exact spelling.

## Predecessor probe (opt-in)

`bcbsma capture --probe-predecessors` asks the portal, by number, for earlier adjustments of reprocessed medical
claims that the index no longer lists (for example the `…00` number behind a listed `…02`). It runs only after a
claim loop that observed every listed claim, at most `probe_max_requests` requests, one attempt each. Probe
observations were **requested by number and were not listed in the portal's index at the time**; every report
labels them so (`listing = probe`). Refusals (403, 404) are preserved as failure bodies and are themselves
evidence that the earlier adjudication was not available through this route. Probe responses never change a
run's status, counts or exit code, but a probe file that fails verification makes the run `incomplete` like
any other corrupt file. The run's observation window covers listed numbers only; the probe's time span is
reported separately.

## Claim visibility and EOB/SHP documents (0.3)

See [visibility-and-documents.md](visibility-and-documents.md). In short: absence from the claims index is recorded
as a visibility observation against a complete, comparable index, never as deletion, and never alters earlier
evidence. Document bytes are stored once, content-addressed under `documents/`, with the portal's JSON wrapper as
the original and the PDF derived from it; `verify` re-derives it. Each document file is copied into the first snapshot that needs it; later snapshots list it by SHA-256 under
`document_references`, naming the snapshot folder that holds it, and `verify-snapshot` fails if that file is missing
or no longer matches (snapshot format 4). Changed content has a new hash and is copied again.
A hash match shows consistency since acquisition, not insurer origin.

## Reordered lines and returns to earlier versions

Recorded changes (`claim_changes`, from `diff.py`) are never altered. `interpret.py` adds two readings on read:

- **Return to an earlier version:** a new version whose canonical content equals an earlier version's is reported as a
  return to that version (exact: equal canonical hashes).
- **Follows service-line order:** a claim-level field that changed while the service lines were only reordered (same
  lines, by content) is shown as not material once the claim's own history proves the dependence: each line order
  always showed its own value, and the value came back when an earlier order came back. Before that, the change
  stays material and is labelled as coinciding with a reorder. Observed first on 2026-12-02 (`completedDate`). The
  lines never state which value the claim field takes, so this is an observed regularity, not a BCBSMA rule.

`claim`, `diff`, the capture progress line and the run change summary use these readings; the stored `is_material`
stays as the diff rules recorded it.

## Time

`retrieved_at` / `observed_at` is the collector's UTC clock when the body was received. Insurer dates (`recievedDate`,
`completedDate`, `claimProcessDate`) are stored as values. They are **not** evidence of when a change happened. A
change between two observations is reported as having occurred somewhere between those two observation times. Nothing
before the first capture can be reconstructed from this archive.

## Resumed runs are not simultaneous snapshots

Each login session of a run is an acquisition **segment** (`initial`, then one `resume` per resume), with its own
start, login and end times. Every response and observation records its segment. `history`, `diff`, the run
manifest and each snapshot's `SNAPSHOT_STATUS.txt` report the run's observation window (earliest and latest
claim observation) and its number of sessions. A run completed by resuming days later holds claims observed days
apart. When dating a change, use each claim's own `observed_at`, never the run's start time.

## Manifests

At the end of each run (and again after each resume), `captures/<run>/manifest.json` (then `manifest.2.json`, …)
lists every archived file with its hashes. Earlier manifests are kept. Each manifest's own SHA-256 is recorded in
`run_manifests`. Manifests never contain request headers.

## Completeness

A run is `complete` only if: the index was retrieved and validated; every unique claim number in it was enumerated;
every expected claim detail was retrieved and validated; every response was archived; and verification passed.
Anything else is `incomplete`, `interrupted` or `failed`, kept in history and resumable. A complete run covers only
what that portal view returned for that scope. It is not proof of account-wide completeness.

## Verification

`bcbsma verify [--all]` recomputes BLOB hashes, compares each file to its BLOB hash, recomputes canonical hashes,
checks manifests, and reports orphan files, leftover temporary files and capture directories without a run.
Exit 20 on any error.

## Snapshots to Dropbox (point-in-time copies)

With `snapshot_dir` configured, every capture publishes
`<snapshot_dir>/<UTC>_<run8>[_<scope>]_<LABEL>/`, where the label is `COMPLETE-VERIFIED`, `PARTIAL-<status>` or
`UNVERIFIED-<status>`. The scope is in the name unless it is `default`. Partial runs are snapshotted too, since their evidence is genuine, but the label and the
plain-language `SNAPSHOT_STATUS.txt` say so. Each snapshot contains `archive.sqlite3` (a consistent online backup using the
rollback journal, integrity-checked), byte-identical copies of the run's capture files, `claims.csv`,
`changes.csv`, and `SNAPSHOT_MANIFEST.json` with SHA-256 of each file. The staged folder must pass `verify_snapshot` before it is published. `bcbsma verify-snapshot <folder>` runs the
same check later on any copy, **without the live archive**: it checks every file against the manifest, flags
unlisted files, runs SQLite `integrity_check`, and confirms each preserved response's BLOB and file copy match the
recorded hash.

### People in a snapshot

`SNAPSHOT_STATUS.txt` names the member(s) BCBSMA listed in the run's claims index (`member.name`,
`member.displayType`, member suffix, claims listed). The manifest (format 3) carries the same under `run.members`,
plus `archive_members` for every scope. `claims.csv`, `changes.csv` and `archive.sqlite3` cover the whole
archive, so the status file also lists the other people they contain, and every CSV row has `member_name` and
`member_role` next to `scope`. Names are kept out of folder names, which appear in sync logs and activity feeds.
Member names are derived from the captured index entries at report time; they are what the index said, not a
separate record. `bcbsma verify-snapshot --all` shows SCOPE and MEMBER for every snapshot, reading older
(format 2) snapshots' members from their bundled database.

It is assembled under a hidden
`.…partial-…` name marked `com.dropbox.ignored` (so Dropbox skips it), verified, made read-only, then renamed into
place and unmarked, so the finished folder appears in one step. Existing snapshots are never modified. A
failed snapshot leaves its `.partial` folder for inspection.

Each snapshot includes the whole database, so total size grows with the number of captures (roughly the size of all
captured bodies per snapshot).

**Limits.** Dropbox sync does not by itself make anything immutable or independently timestamped. Anyone with write
access to the folder can change or delete files, and Dropbox's server times are not a trusted timestamp. The
manifest hashes let a later reader check a snapshot against the source archive or another copy.

**Not independent attestation.** Every hash is stored next to the data it covers, and nothing is signed. Someone
able to rewrite both the database and the files can rewrite the hashes too. Verification detects accidental
corruption and unsophisticated edits, not a deliberate, consistent rewrite. Ways to strengthen it (not yet
implemented): sign each `SNAPSHOT_MANIFEST.json` with a key kept off this machine; keep each manifest's SHA-256
somewhere independent (for example, email it to counsel, whose mail server timestamps it); obtain an RFC 3161
timestamp; and periodically verify snapshots against a separate encrypted backup.
