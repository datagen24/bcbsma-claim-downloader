# Proposal for the Claims Explorer: schemas 7 and 8

A request, not a change: nothing in `tools/claims-explorer` was modified. Checked on 2026-11-12 with the
Explorer's own `scripts/collector_pin.py --collector <this worktree> status` (read-only):

- evidence contract v1: **honoured** (no audit event or required key removed or retyped);
- canonical form, diff and negation parity: **matches** (golden vectors unchanged; `hashing.py`, `diff.py`,
  `models.py` and `linker.py` are untouched);
- schema 8 is **not pinned**, so an archive upgraded to 8 is `unsupported` in the Explorer until it is pinned
  (or served as `untested_newer` with `CLAIMS_EXPLORER_ALLOW_NEWER_SCHEMA=1`).

## What does not change

No existing table, column, index, trigger or semantic changes. Every table and column in `compatibility.md`'s
required and optional lists is as before. Two behaviours are new and visible through existing tables:

1. **Observations of unlisted claims.** `capture --recheck-absent` adds `claim_observations` (and
   `raw_responses`) for claims absent from that run's index. A run may therefore have more observations than
   `expected_claim_count`. They are not probe-recovered (`probe_requests` has no row for them; the claim was listed
   in an earlier run), and the latest-state rule ("greatest `observed_at`") correctly makes such a retrieval the
   claim's latest state.
2. **Audit events.** New types `recheck_started`, `recheck_finished`, `documents_finished`, `discovery_ingested`.
   Per contract v1 these need no change on either side. `run_finalized` is unchanged.

## New, optional, read-only interfaces

| Feature | Table / view | Columns the Explorer would need |
|---|---|---|
| `index_snapshots` | `index_snapshots` | run_id, scope, retrieved_at, completeness, completeness_basis, pagination, distinct_claim_count, comparability_key, evaluator_version |
| `index_rechecks` | `direct_retrievals` | run_id, scope, claim_number, requested_at, outcome, http_status, response_id, failed_response_id |
| `documents` | `document_retrievals` | retrieval_id, run_id, discovery_session, scope, claim_number, claim_number_basis, portal_document_id, category, portal_naming, requested_at, retrieved_at, acquisition, http_status, outcome, content_relation, response_sha256, document_sha256 |
| `documents` | `document_contents` | content_sha256, size_bytes, media_type, archive_path (bytes read only by an evidence route, by key, size-capped) |
| `document_listings` | `document_listings`, `document_listing_entries` | listing_id, run_id, discovery_session, scope, retrieved_at, completeness, entry_count; position, portal_document_id, claim_number, statement_date, service_from_date |
| `document_associations` | view `document_claim_associations` | scope, claim_number, portal_document_id, basis, listing_id, retrieval_id, document_sha256, observed_at |

Each feature should switch off cleanly when its table is missing (archives at 3–6).

## The five states the Explorer must distinguish

Derive them exactly as `bcbsma_archive.visibility.scope_visibility` does (`bcbsma report visibility --json`
prints the result, and could become a parity vector):

| Explorer state | Rule |
|---|---|
| never observed | no `index_entries` and no `claim_observations` row for `(scope, claim_number)` |
| observed historically, absent from a later complete index | `index_state = not_observed_in_index` |
| absent from search but directly retrievable | `not_observed_in_index` and a `claim_observations.observed_at` later than the first complete absence |
| cannot currently be retrieved | `not_observed_in_index` and a claim-specific failure after the last success (`direct_retrievals` outcome `not_found`/`forbidden`/`http_error`/`mismatch`/`invalid`, or the matching `fetch_attempts` outcomes) |
| current visibility unknown | `index_incomplete` or `index_not_comparable` |

Index completeness for runs before schema 7 has no row: evaluate it from the preserved index body with the same
rules (`visibility.evaluate_index`), labelled "retrospective". Never use `capture_runs.is_complete` (claim-detail
completeness) as index completeness, and never read `index_membership_changes` as a disappearance list (it compares
with the previous run regardless of completeness).

## Snapshot format 4

Snapshots now carry `document_references` in `SNAPSHOT_MANIFEST.json`: document files (by SHA-256) already held by
an earlier snapshot folder beside it, named in `snapshot`. They are not copied again. A mirror of
`verify_snapshot` should resolve `<parent>/<snapshot>/<path>` and compare the hash, and should treat a missing or
changed referenced file as a failure. A snapshot folder moved without its siblings fails this check on purpose.

## Interpretation layer (2026-12-02)

`bcbsma_archive.interpret` reclassifies, on read only, claim-level changes that follow service-line order (proven
by the claim's own history) and marks versions identical to an earlier one as returns to it. The stored
`claim_changes.is_material` is unchanged and `diff.py` is untouched, so the parity vectors still hold. To show the
same reading, mirror `interpret_claim` (rules in its docstring) and label it as an observed regularity. Also new:
`report absent` explains date-based dropouts (`retention.explain_dropout`) and lists claims due to age out
(`retention.due_to_age_out`).

## Schema 12 (2026-12-14)

Adds `auth_rx_document_lists` and `auth_rx_document_retrievals` (pharmacy letters). No existing table changes; a
re-pin is needed. Never display or export a stored list response's `url` values: they are signed storage URLs
(expiring credentials). The retrieval rows already hold them without the query.

## Wording requested

- "Not in the latest complete claims index", never "deleted", "expired" or "removed by BCBSMA".
- Documents: "SHP (API: EOB)"; "hash matches the bytes stored at acquisition", never "authentic" or "verified
  from BCBSMA".
- Retention: "candidate boundary (configuration, unverified)" and the observed bracket, never an expiry date.
- An association basis is shown with every claim/document link; identical bytes for two claims are two links.

## Suggested Explorer steps

1. `collector_pin.py pin <commit>` once the user approves migrations 7 and 8 (commit `a564895` or later).
2. Add the optional features above to `schema.py` and `reader.py`.
3. Add `scope_visibility` outputs for the synthetic fixtures to `tests/data/collector_vectors.json`.
