# Database

`<archive>/archive.sqlite3`. Mode `0600`. WAL journaling, `synchronous=FULL`, `foreign_keys=ON` (set on every
connection), `busy_timeout=30s`. All writes use explicit `BEGIN IMMEDIATE … COMMIT` transactions.

SQLite is not tamper-proof. The append-only triggers stop the application (and casual mistakes) from changing
evidence. Anyone with file access can still rewrite the file. Integrity rests on the hashes, the duplicate
filesystem copy, `bcbsma verify`, and copies held elsewhere (snapshots, backups).

## Tables

Evidence tables (append-only; `UPDATE` and `DELETE` raise `… is append-only`):

| Table | One row per | Key columns |
|---|---|---|
| `failed_responses` | non-200 response body (separate evidence category; never an observation or version) | `http_status`, `body` BLOB, `raw_sha256`, `redacted` + `original_sha256` (set only if the body echoed a session secret and was redacted), `archive_path` under `failures/` |
| `raw_responses` | successful (HTTP 200) response body | `response_id`, `run_id`, `endpoint`, `claim_number`, `retrieved_at`, `http_status`, `acquisition` (`observed`/`requested`), `request_metadata` (sanitized JSON), `response_metadata` (allowlisted headers), `body` BLOB, `raw_sha256`, `canonical_sha256`, `canonical_version`, `parse_error`, `archive_path` (relative) |
| `fetch_attempts` | request attempt or archive event | `outcome` (`archived`, `rate_limited`, `auth_error`, `forbidden`, `transient_http_error`, `http_error`, `network_error`), `http_status`, `retry_after_seconds`, scrubbed `error` |
| `index_entries` | position in a captured index | `claim_number`, `claim_number_was_string`, `is_duplicate`, `member_suffix`, status, amounts, `entry_json` |
| `claim_observations` | successful, validated claim-detail retrieval | `scope`, `segment_id`; `run_id`+`claim_number` unique; `response_id`; `version_id`; `raw_changed`; `canonical_changed` |
| `claim_versions` | distinct canonical content of a claim over time, **per scope** | `scope`, `version_seq` (unique per `scope`+`claim_number`), `canonical_sha256`, `first_response_id`, `first_observed_at`, normalized header fields (`received_date` is mapped from the API's `recievedDate`) |
| `claim_services` | service line of a version | `position` (original array index), codes, dates, units, NPI, line amounts, `service_json`; no invented line identifier |
| `claim_changes` | field-level difference between successive versions | `json_path`, `change_type`, `category`, `is_material`, `previous_value`/`current_value` (JSON text; SQL NULL means absent), from/to version and observation |
| `claim_validation_issues` | problem with a preserved detail response | `severity`, `reason` (`invalid_json`, `not_an_object`, `claim_number_mismatch`, `claim_number_not_json_string`) |
| `run_manifests` | manifest file written | `archive_path`, `sha256` |
| `index_membership_changes` | claim that appeared in / was absent from an index vs. the previous same-scope run; appearances are exported in `changes.csv` as `change_source` = `index membership`; both kinds are counted in each run's summary | `change` |
| `archive_documents` | unused (schema 3 placeholder; superseded by the schema 8 document tables, left untouched) | hash, filename, type, claim, retrieval time |
| `index_snapshots` | acquired primary claims index of a run (schema 7) | `response_id`, `retrieved_at`, request shape (`endpoint_host`/`_path`, `query_keys`), `top_level_keys`, `pagination` (`none_observed`/`indicated`), entry/distinct/duplicate/invalid counts, `completeness` (`complete`/`incomplete`/`undetermined`) + `completeness_basis`, `comparability_key`, `evaluator_version` |
| `direct_retrievals` | opt-in recheck by number of a claim absent from a complete index (schema 7) | `claim_number`, `absent_snapshot_id`, `requested_at`, `outcome` (`retrieved`, `mismatch`, `invalid`, `forbidden`, `forbidden_unconfirmed`, `not_found`, `auth_error`, `rate_limited`, `http_error`, `network_error`), `http_status`, `response_id` or `failed_response_id`, scrubbed `error` |
| `operator_lookups` | claim number supplied by the operator (from a paper EOB or provider records) and requested by number (schema 9) | `claim_number`, `source`, `requested_at`, `outcome` (`retrieved`, `mismatch`, `invalid`, `already_observed`, `forbidden`, `forbidden_unconfirmed`, `not_found`, `auth_error`, `rate_limited`, `http_error`, `network_error`), `http_status`, `response_id` or `failed_response_id`, `control_response_id` (the claims index request after a 403), `detail_control_claim_number` and `detail_control_response_id` (the already-captured claim whose detail was then served over the same login; both controls are required for `forbidden`), scrubbed `error` |
| `document_contents` | distinct byte sequence of the document family, stored once (schema 8) | `content_sha256` (key), `size_bytes`, `media_type`, `archive_path` (`documents/<aa>/<sha>.<ext>`), `pdf_header`, `pdf_eof_marker` |
| `document_listings` | `my-eobs` (SHP page) listing response (schema 8) | `run_id` or `discovery_session`, `acquisition`, `http_status`, sanitized request/response metadata, `content_sha256`, `entry_count`, `completeness` + basis |
| `document_listing_entries` | statement in a listing | `portal_document_id` (`eobDataIdentifier`), `claim_number` (`claimID`), `statement_date`, service dates, `entry_json` |
| `document_retrievals` | `v3/eob-document` response (schema 8) | `run_id` or `discovery_session`, `scope`, `claim_number` (the `X-ClaimNumber` sent) + `claim_number_basis`, `listing_id`, `portal_document_id`, `category` (`SHP`), `portal_naming`, `requested_at`/`retrieved_at`, `acquisition`, `http_status`, metadata, `response_sha256` (the JSON wrapper as received), `document_sha256` (the PDF derived from it; set only when `outcome = stored`), `outcome`, `content_relation` (`first`/`identical_to_previous`/`differs_from_previous`), `error` |
| `auth_listings` | Authorizations & Referrals listing response (`my-authorizations-and-referrals`, schema 11) | `run_id`+`segment_id` or `discovery_session`, `scope`, `acquisition`, `http_status`, `api_version`, sanitized request/response metadata, `content_sha256` (the body, stored in `document_contents`), `parse_error`, `entry_count`, `sections_available`/`sections_unavailable` (a section the portal returned as null is unavailable, not empty), `completeness` + basis |
| `auth_listing_entries` | authorization or referral in a listing | `section` (`medicalAuthorizations`, `medicalReferrals`, `pharmacyAuthorizations`), `position`, `authorization_number`, `medhok_id`, `member_suffix`, `status`, approved dates, `decision_date`, `intake_source`, `entry_canonical_sha256`, `entry_json` |
| `auth_letter_retrievals` | `my-authorization-document` response for one medical authorization (schema 11) | `section`, `authorization_number`, `medhok_id` (the identifier sent), `listing_id`, `requested_at`/`retrieved_at`, `acquisition`, `http_status`, metadata, `response_sha256` (the JSON as received), `document_sha256` (the PDF decoded from `encodedDoc`; set only when `outcome = stored`), `outcome` (as `document_retrievals`), `content_relation`, `error` |
| `probe_requests` | request made by the opt-in predecessor probe | `claim_number` requested, `trigger_claim_number`, `requested_at`, `response_id` or `failed_response_id`, `outcome` (definitive: `matched`, `mismatch`, `invalid`, `forbidden`, `not_found`; inconclusive: `forbidden_unconfirmed`, `auth_error`, `rate_limited`, `http_error`, `network_error`). A partial unique index allows one definitive answer per scope and number |
| `audit_events` | application action | `event_type`, `run_id`, `detail` (no PHI, no secrets) |

View (read-only): `document_claim_associations` lists every supported claim/document association with its basis
(`listing_entry`: the listing names the claim under that statement identifier; `retrieved_by_claim_number`: a
stored document was returned for that claim number). Identical bytes for two claims yield separate rows.

Derived (mutable, rebuildable, no append-only triggers; no evidence table references them):

| Table | One row per | Key columns |
|---|---|---|
| `claim_keys` | keyed medical claim number per scope | `claim_base` (digits 1–13), `adjustment_seq` (14–15), `embedded_date` (4–8 as YYDDD), `claim_type_source` (`index`/`details`), `parser_version` |
| `claim_links` | predecessor→successor pair, or successor with no captured predecessor | `link_type` (`superseded`, `coexisting`, `predecessor_unobserved`), `reference_run_id`, compared `from_version_id`/`to_version_id`, `basis` JSON, `status` (`active`/`replaced`), `replaced_by_link_id`, `linker_version` |
| `claim_link_changes` | field-level difference across a link | as `claim_changes`, plus `link_id`; `$.claimNumber`/`$.eobClaimNumber` are non-material |

Links are an inference from the claim-number format, not something the portal states. `bcbsma relink --rebuild`
deletes and rebuilds all three from the evidence tables; every pass and rebuild is recorded in `audit_events`.

Mutable bookkeeping: `capture_segments` (one row per login session of a run: `initial` or `resume`, with
`started_at`, `session_established_at`, `ended_at`, `outcome`; every response and observation carries its
`segment_id`), and `capture_runs` (`status` ∈ `running`, `complete`, `incomplete`, `interrupted`, `failed`, and from
schema 10 `lookups_only`; counts; `is_complete`; `error_summary`; `index_response_id`; `resume_count`).
`lookups_only` marks a `capture --lookups-only` run that did all it was asked: the index archived, every supplied
number answered, verification passed. It has `is_complete` = 0 (by design it requested none of the listed claims),
no `error_summary`, exit code 0, and cannot be resumed.

### Conventions

- Timestamps: ISO-8601 UTC with offset and microseconds.
- Money: exact decimal strings (`"200.00"`, `"45.1"`), never floats. Values are parsed with `Decimal`.
- Claim numbers: always strings. A numeric claim number from the API is converted and flagged.
- Claim identity is `(scope, claim_number)`. The same claim number seen under two scopes has two independent
  version histories, and diffs never pair claims across scopes. A member change within one scope shows up as a
  `member` category change.
- "Latest" state is derived by query (`ORDER BY observed_at`), never by a pointer that would need updating.
- A version is created only when canonical content differs from the claim's latest version. A→B→A produces three
  versions, because versions describe history.

## Migrations

`migrations.py` holds an ordered list of SQL scripts. Each runs in its own transaction, is recorded in
`schema_migrations`, and sets `PRAGMA user_version`. They run automatically when the database is opened. A
database whose version is **newer** than the code is refused, never downgraded. To change the schema, append a new
migration; never edit an applied one. (Before the first live capture, migrations 1–2 were revised in place to add
scopes, segments and `failed_responses`; no archive existed at that point.)

| Version | Name |
|---:|---|
| 1 | `evidence_core`: runs, segments, raw and failed responses, attempts, audit |
| 2 | `claim_history`: index entries, versions, observations, services, changes, validation issues |
| 3 | `manifests_documents_membership` |
| 4 | `reprocessing_links`: derived `claim_keys`, `claim_links`, `claim_link_changes` (v0.2, issue 0001) |
| 5 | `predecessor_probe`: evidence table `probe_requests` (v0.2, issue 0002) |
| 6 | `link_comparison_times`: `claim_links` gains `from/to_observation_id`, `from/to_observed_at`, `retrospective_comparison` (derived) |
| 7 | `index_visibility`: evidence tables `index_snapshots`, `direct_retrievals` (0.3). Runs captured before 7 get no rows; their index is evaluated from its preserved body when read |
| 8 | `documents`: evidence tables `document_contents`, `document_listings`, `document_listing_entries`, `document_retrievals`, view `document_claim_associations` (0.3) |
| 9 | `operator_lookups`: evidence table `operator_lookups` (0.4). No existing table changes |
| 10 | `lookups_only_status`: `capture_runs.status` also allows `lookups_only` (0.4). The CHECK constraint is widened in place by SQLite's documented `writable_schema` procedure; no stored row changes. Checked on a copy of the live archive: integrity and foreign-key checks clean, every run unchanged |
| 11 | `authorizations`: evidence tables `auth_listings`, `auth_listing_entries`, `auth_letter_retrievals` (0.4). Only adds tables, indexes and triggers. The Claims Explorer pins known schemas (`schema_snapshots/pins.json`) and needs a re-pin for 11 |
| 12 | `pharmacy_letters`: evidence tables `auth_rx_document_lists` (each `my-prior-auth-rx-docs` response) and `auth_rx_document_retrievals` (each listed PDF fetched without portal credentials; URL stored without its signed query). Only adds tables, indexes and triggers; the Explorer needs a re-pin for 12 |

Migrations 7 and 8 only add tables, indexes, triggers and a view; no existing row, column or trigger changes
(checked on a copy of the live archive: every pre-existing evidence table and all capture files byte-identical
after the upgrade). Recovery is the same as for any upgrade: the automatic pre-upgrade backup in `backups/` is the
archive exactly as it was; there is no down-migration. Document files under `documents/` are new files only.
