# Implementation plan, assumptions and test map

## Phases

| Phase | Scope | State |
|---|---|---|
| 1 Foundation | project, config, schema + migrations, archive writer, hashing, CLI skeleton | done |
| 2 Auth + API | Playwright login detection, header capture, index capture, detail retrieval, `--limit` | done; **live portal unverified** |
| 3 Complete collection | pacing, retries, 401/403/429, checkpoints, completeness, resume, orphan recovery | done |
| 4 History | versions, field-level diffs, service matching, reports, `diff` | done |
| 5 Hardening | verify, export, docs, launchd examples, token-leak tests, snapshots to a synced folder | done |

Done in 0.3: claim visibility (schema 7) and EOB/SHP documents (schema 8), see visibility-and-documents.md;
`archive_documents` stays unused. Next milestones (not started): optional RFC 3161 timestamping of snapshot
manifests.

## Assumptions about the undocumented API

Each was taken from the sanitized schemas or the specification, not from documentation. Each is handled
defensively.

1. `GET …/user-claims/v1/my-claims` returns `{"claimsSummary": …, "claims": [ … ]}`. If `claims` is missing, null or
   not an array, the index is invalid: the run fails and the body is preserved.
2. Each index entry carries `claimNumber` as a string. Numeric values are converted and flagged; entries without one
   are counted as invalid positions.
3. Claim detail is `GET …/claim-details` with the claim in the `X-ClaimNumber` request header, and no query string.
4. A detail response's `claimNumber` should equal the requested number. Otherwise the body is preserved, a
   `claim_number_mismatch` is recorded, and the claim is not counted as captured.
5. `recievedDate` (sic) is the received date; `receivedDate` is also accepted if the API ever corrects it.
6. `services` is an array without a stable line identifier. Lines are matched by content and attributes, never by
   index alone.
7. Money fields are JSON numbers (the index mixes integer and decimal). They are parsed as exact decimals.
8. Authentication is a bearer token plus `X-Client*` headers injected by the Angular app, with cookies possibly also
   required. The client version is copied from live traffic, never hardcoded.
9. A 403 can be claim-specific; a 401 means the session is gone.
10. Status vocabulary is unknown. The denial report matches status text containing "deni" or "reject"
    (case-insensitive), and reports every observed status for those claims so the reader can judge.
11. The portal view may be filtered (by member or date). That is why scope labels exist and index completeness is
    per scope.
12. The number of claims in the index is always enumerated, never assumed.

## Deviations from the specification

- Added `bcbsma report …` (denials, amounts, procedures, absent, completeness) and `bcbsma snapshot`, beyond the
  listed commands. These cover the section 9 reports and the user's request for point-in-time copies in the Dropbox
  case folder.
- The default archive root is `~/Library/Application Support/bcbsma-archive/` rather than a `bcbsma-archive/`
  folder next to the code, to keep the live SQLite database out of Dropbox. Synced copies go through `snapshot_dir`.
- Non-200 bodies are stored in a separate `failed_responses` category (added after review); every 200 body is
  stored, valid or not.
- Added `bcbsma verify-snapshot`, acquisition segments, and per-scope claim identity after the 2026-11-10 review.
  Migrations 1–2 were revised in place because no archive existed yet.
- Manifest signing and independent digest retention are not implemented (see evidence-integrity.md).
- Claim-details responses that the portal UI fetches on its own (if you click around during a run) are not
  archived. Only the collector's own requests and the portal's index request are.

## Test map (specification section 13)

| # | Requirement | Tests |
|---:|---|---|
| 1 | valid index parsing | `test_parsing::test_01_valid_index_parsing`, `test_collector::test_complete_capture` |
| 2 | empty claims list | `test_02_empty_claims_list_is_valid`, `test_empty_index_is_complete_with_zero_claims` |
| 3 | duplicate claim ids | `test_03_duplicate_claim_identifiers_are_enumerated_once`, `test_03_duplicates_requested_once` |
| 4 | leading zeros | `test_04_leading_zero_identifiers_stay_strings`, `test_numeric_claim_number_is_flagged_not_trusted` |
| 5 | nullable fields | `test_05_nullable_fields_may_be_populated` |
| 6 | unknown fields | `test_06_unknown_fields_tolerated_and_hashed`, `test_14_raw_bytes_preserved_exactly_in_db_and_file` |
| 7 | multiple service lines | `test_07_multiple_service_lines_preserve_position` |
| 8 | missing optional fields | `test_08_missing_optional_fields` |
| 9 | claim number mismatch | `test_09_claim_number_mismatch_is_preserved_but_not_successful` |
| 10 | partial retrieval failure | `test_10_partial_retrieval_failure`, `test_invalid_json_detail_preserved_and_counted_failed` |
| 11 | HTTP 401/403 | `test_11_http_401_interrupts_without_retry`, `test_11_http_403_single_is_per_claim_consecutive_interrupts` |
| 12 | HTTP 429 + retry | `test_12_http_429_honors_retry_after_then_succeeds`, `test_12_retry_after_beyond_cap_interrupts`, `test_bounded_backoff_for_network_errors` |
| 13 | interrupt + resume | `test_13_interrupted_collection_and_resume_without_duplicates`, `test_limit_run_is_incomplete_and_resumable` |
| 14 | raw preservation | `test_14_raw_bytes_preserved_exactly_in_db_and_file`, `test_end_to_end_capture_through_browser` |
| 15 | hash verification | `test_15_verify_detects_modified_and_missing_files`, `test_15_verify_detects_modified_manifest_and_db_blob` |
| 16 | canonical equivalence | `test_16_semantically_identical_json_shares_canonical_hash`, `test_repeat_capture_adds_observations_and_versions_only_on_change` |
| 17 | status change | `test_17_status_change_is_material_status_category`, `test_cli_reports` |
| 18 | financial change | `test_18_financial_changes_claim_and_line_level` |
| 19 | lines added/removed | `test_19_service_line_added_and_removed` |
| 20 | ambiguous matching | `test_20_ambiguous_service_matching_is_reported_not_invented` |
| 21 | disappearance | `test_21_claim_disappearance_reported_as_absence` |
| 22 | transaction rollback | `test_22_transaction_rollback_leaves_no_partial_rows` |
| 23 | orphan recovery | `test_23_orphan_file_recovery_on_resume` |
| 24 | migrations | `test_24_migration_compatibility`, `test_newer_schema_is_refused` |
| 25 | no token persistence | `test_25_tokens_never_persisted`, `test_end_to_end_capture_through_browser`, `test_transport_errors_are_scrubbed`, `test_scrub_removes_header_lines_and_tokens` |
| 26 | scope separation | `test_26_scope_separation`, `test_review_fixes::test_same_claim_number_in_two_scopes_never_shares_history`, `test_claim_absence_only_reported_within_its_scope` |
| — | resume segments / observation window | `test_resume_records_separate_segments_and_window` |
| — | non-200 bodies preserved | `test_non_200_bodies_are_preserved_but_never_observations`, `test_failure_body_echoing_a_secret_is_redacted` |
| — | snapshot labels, gate, standalone verify | `test_partial_snapshot_is_labelled_and_verifies_standalone`, `test_complete_snapshot_label`, `test_snapshot_gate_blocks_publication` |

Browser tests (`tests/test_browser.py`) run headless Chromium against a mock portal on `127.0.0.1`. They are skipped
when the Playwright browser build is not installed.
