"""Explicit, forward-only schema migrations.

Each migration runs in its own transaction and is recorded in
``schema_migrations``; ``PRAGMA user_version`` mirrors the latest version.
A database newer than this code is refused rather than modified.
"""

import sqlite3
from dataclasses import dataclass

from .timeutil import now_iso


class SchemaTooNewError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    description: str = ""
    release: str = ""


def _append_only(table: str) -> str:
    return f"""
CREATE TRIGGER {table}_no_update BEFORE UPDATE ON {table}
BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END;
CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END;
"""


M001 = """
CREATE TABLE capture_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    scope TEXT NOT NULL,
    collector_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running','complete','incomplete','interrupted','failed')),
    expected_claim_count INTEGER,
    successful_claim_count INTEGER NOT NULL DEFAULT 0,
    failed_claim_count INTEGER NOT NULL DEFAULT 0,
    is_complete INTEGER NOT NULL DEFAULT 0 CHECK (is_complete IN (0,1)),
    error_summary TEXT,
    claim_limit INTEGER,
    browser TEXT,
    transport TEXT,
    index_response_id TEXT,
    resume_count INTEGER NOT NULL DEFAULT 0,
    last_resumed_at TEXT
);

-- One row per acquisition session (the initial capture and each resume). A resumed run spans
-- several sessions, possibly days apart; its claims are not one simultaneous snapshot.
CREATE TABLE capture_segments (
    segment_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_no INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('initial','resume')),
    started_at TEXT NOT NULL,
    session_established_at TEXT,
    ended_at TEXT,
    outcome TEXT,
    UNIQUE (run_id, segment_no)
);

CREATE TABLE raw_responses (
    response_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    endpoint TEXT NOT NULL CHECK (endpoint IN ('my-claims','claim-details')),
    claim_number TEXT,
    retrieved_at TEXT NOT NULL,
    http_method TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    url TEXT NOT NULL,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    body BLOB NOT NULL,
    body_size INTEGER NOT NULL,
    raw_sha256 TEXT NOT NULL,
    canonical_sha256 TEXT,
    canonical_version TEXT,
    parse_error TEXT,
    archive_path TEXT NOT NULL UNIQUE
);
CREATE INDEX raw_responses_run ON raw_responses(run_id, endpoint);
CREATE INDEX raw_responses_claim ON raw_responses(claim_number);

-- Non-200 responses: preserved as evidence of access failures, never turned into observations.
CREATE TABLE failed_responses (
    response_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    endpoint TEXT NOT NULL CHECK (endpoint IN ('my-claims','claim-details')),
    claim_number TEXT,
    retrieved_at TEXT NOT NULL,
    http_method TEXT NOT NULL,
    http_status INTEGER NOT NULL,
    url TEXT NOT NULL,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    body BLOB NOT NULL,
    body_size INTEGER NOT NULL,
    raw_sha256 TEXT NOT NULL,
    redacted INTEGER NOT NULL DEFAULT 0 CHECK (redacted IN (0,1)),
    original_sha256 TEXT,
    archive_path TEXT NOT NULL UNIQUE
);
CREATE INDEX failed_responses_run ON failed_responses(run_id, claim_number);

CREATE TABLE fetch_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    failed_response_id TEXT REFERENCES failed_responses(response_id),
    endpoint TEXT NOT NULL,
    claim_number TEXT,
    attempt_no INTEGER NOT NULL,
    attempted_at TEXT NOT NULL,
    http_status INTEGER,
    outcome TEXT NOT NULL,
    retry_after_seconds REAL,
    error TEXT
);
CREATE INDEX fetch_attempts_run ON fetch_attempts(run_id, claim_number);

CREATE TABLE audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    run_id TEXT,
    detail TEXT NOT NULL DEFAULT '{}'
);
""" + "".join(_append_only(t) for t in ("raw_responses", "failed_responses", "fetch_attempts", "audit_events"))

M002 = """
CREATE TABLE index_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    response_id TEXT NOT NULL REFERENCES raw_responses(response_id),
    position INTEGER NOT NULL,
    claim_number TEXT,
    claim_number_was_string INTEGER NOT NULL,
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    member_suffix TEXT,
    claim_type TEXT,
    status TEXT,
    display_status TEXT,
    date_of_service TEXT,
    amount_charged TEXT,
    amount_owed TEXT,
    entry_canonical_sha256 TEXT NOT NULL,
    entry_json TEXT NOT NULL,
    UNIQUE (response_id, position)
);
CREATE INDEX index_entries_run ON index_entries(run_id, claim_number);

-- Claim identity is (scope, claim_number): two scopes never share a version history.
CREATE TABLE claim_versions (
    version_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    version_seq INTEGER NOT NULL,
    canonical_sha256 TEXT NOT NULL,
    canonical_version TEXT NOT NULL,
    previous_version_id TEXT REFERENCES claim_versions(version_id),
    first_response_id TEXT NOT NULL REFERENCES raw_responses(response_id),
    first_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    first_observed_at TEXT NOT NULL,
    member_suffix TEXT,
    claim_type TEXT,
    claim_status TEXT,
    display_claim_status TEXT,
    claim_status_description TEXT,
    eob_claim_number TEXT,
    date_of_service TEXT,
    first_date_of_service TEXT,
    last_date_of_service TEXT,
    received_date TEXT,
    completed_date TEXT,
    claim_process_date TEXT,
    provider_npi TEXT,
    amount_charged TEXT,
    amount_allowed TEXT,
    amount_covered TEXT,
    amount_covered_other TEXT,
    copayment TEXT,
    applied_to_deductible TEXT,
    coinsurance TEXT,
    amount_not_covered TEXT,
    amount_owed TEXT,
    blue_cross_discount TEXT,
    service_count INTEGER NOT NULL,
    UNIQUE (scope, claim_number, version_seq)
);

CREATE TABLE claim_observations (
    observation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    response_id TEXT NOT NULL UNIQUE REFERENCES raw_responses(response_id),
    version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    observed_at TEXT NOT NULL,
    member_suffix TEXT,
    raw_changed INTEGER NOT NULL,
    canonical_changed INTEGER NOT NULL,
    previous_observation_id TEXT REFERENCES claim_observations(observation_id),
    UNIQUE (run_id, claim_number)
);
CREATE INDEX claim_observations_claim ON claim_observations(scope, claim_number, observed_at);

CREATE TABLE claim_services (
    service_id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    position INTEGER NOT NULL,
    service_type TEXT,
    procedure_code TEXT,
    procedure_code_desc TEXT,
    diagnostic_code TEXT,
    diagnostic_code_desc TEXT,
    first_date_of_service TEXT,
    last_date_of_service TEXT,
    unit_of_service TEXT,
    provider_npi TEXT,
    line_message_code TEXT,
    line_message_code_desc TEXT,
    amount_charged TEXT,
    amount_allowed TEXT,
    amount_covered TEXT,
    amount_covered_other TEXT,
    copayment TEXT,
    applied_to_deductible TEXT,
    coinsurance TEXT,
    amount_not_covered TEXT,
    amount_owed TEXT,
    blue_cross_discount TEXT,
    service_json TEXT NOT NULL,
    UNIQUE (version_id, position)
);

CREATE TABLE claim_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    from_version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    to_version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    from_observation_id TEXT REFERENCES claim_observations(observation_id),
    to_observation_id TEXT NOT NULL REFERENCES claim_observations(observation_id),
    detected_at TEXT NOT NULL,
    detected_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    json_path TEXT NOT NULL,
    change_type TEXT NOT NULL,
    category TEXT NOT NULL,
    is_material INTEGER NOT NULL,
    previous_value TEXT,
    current_value TEXT,
    note TEXT
);
CREATE INDEX claim_changes_claim ON claim_changes(claim_number);

CREATE TABLE claim_validation_issues (
    issue_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    claim_number TEXT NOT NULL,
    response_id TEXT NOT NULL REFERENCES raw_responses(response_id),
    severity TEXT NOT NULL CHECK (severity IN ('error','warning')),
    reason TEXT NOT NULL,
    detail TEXT
);
""" + "".join(
    _append_only(t)
    for t in ("index_entries", "claim_versions", "claim_observations", "claim_services", "claim_changes",
              "claim_validation_issues")
)

M003 = """
CREATE TABLE run_manifests (
    manifest_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    generated_at TEXT NOT NULL,
    archive_path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL
);

CREATE TABLE archive_documents (
    document_id TEXT PRIMARY KEY,
    claim_number TEXT,
    run_id TEXT REFERENCES capture_runs(run_id),
    document_type TEXT NOT NULL,
    original_filename TEXT,
    archive_path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    retrieved_at TEXT NOT NULL,
    source TEXT NOT NULL,
    note TEXT
);

CREATE TABLE index_membership_changes (
    membership_change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    previous_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    change TEXT NOT NULL CHECK (change IN ('appeared_in_index','absent_from_index')),
    detected_at TEXT NOT NULL
);
""" + "".join(_append_only(t) for t in ("run_manifests", "archive_documents", "index_membership_changes"))

# Derived, rebuildable linker output (issue 0001). Deliberately no append-only triggers, and no evidence
# table references these tables.
M004 = """
CREATE TABLE claim_keys (
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    claim_base TEXT NOT NULL,
    adjustment_seq INTEGER NOT NULL,
    embedded_date TEXT,
    claim_type_source TEXT NOT NULL CHECK (claim_type_source IN ('index','details')),
    parser_version TEXT NOT NULL,
    PRIMARY KEY (scope, claim_number)
);
CREATE INDEX claim_keys_family ON claim_keys(scope, claim_base);

CREATE TABLE claim_links (
    link_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL,
    claim_base TEXT NOT NULL,
    from_claim_number TEXT,
    to_claim_number TEXT NOT NULL,
    link_type TEXT NOT NULL CHECK (link_type IN ('superseded','coexisting','predecessor_unobserved')),
    reference_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    from_version_id TEXT REFERENCES claim_versions(version_id),
    to_version_id TEXT REFERENCES claim_versions(version_id),
    basis TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active','replaced')),
    replaced_by_link_id TEXT REFERENCES claim_links(link_id),
    linker_version TEXT NOT NULL,
    detected_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    detected_at TEXT NOT NULL,
    CHECK ((link_type = 'predecessor_unobserved') = (from_claim_number IS NULL))
);
CREATE UNIQUE INDEX claim_links_pair ON claim_links (scope, from_claim_number, to_claim_number)
    WHERE from_claim_number IS NOT NULL;
CREATE UNIQUE INDEX claim_links_unobserved ON claim_links (scope, to_claim_number)
    WHERE link_type = 'predecessor_unobserved';
CREATE INDEX claim_links_family ON claim_links(scope, claim_base);

CREATE TABLE claim_link_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    link_id TEXT NOT NULL REFERENCES claim_links(link_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    from_version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    to_version_id TEXT NOT NULL REFERENCES claim_versions(version_id),
    from_observation_id TEXT REFERENCES claim_observations(observation_id),
    to_observation_id TEXT NOT NULL REFERENCES claim_observations(observation_id),
    detected_at TEXT NOT NULL,
    detected_run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    json_path TEXT NOT NULL,
    change_type TEXT NOT NULL,
    category TEXT NOT NULL,
    is_material INTEGER NOT NULL,
    previous_value TEXT,
    current_value TEXT,
    note TEXT
);
CREATE INDEX claim_link_changes_link ON claim_link_changes(link_id);
"""

DERIVED_TABLES = ("claim_keys", "claim_links", "claim_link_changes")

# Opt-in predecessor probe (issue 0002). Evidence: append-only, references evidence tables only.
PROBE_DEFINITIVE = ("matched", "mismatch", "invalid", "forbidden", "not_found")
M005 = """
CREATE TABLE probe_requests (
    probe_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    trigger_claim_number TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    response_id TEXT REFERENCES raw_responses(response_id),
    failed_response_id TEXT REFERENCES failed_responses(response_id),
    outcome TEXT NOT NULL CHECK (outcome IN ('matched','mismatch','invalid','forbidden','not_found',
        'forbidden_unconfirmed','auth_error','rate_limited','http_error','network_error'))
);
CREATE INDEX probe_requests_run ON probe_requests(run_id);
CREATE UNIQUE INDEX probe_requests_definitive ON probe_requests (scope, claim_number)
    WHERE outcome IN ('matched', 'mismatch', 'invalid', 'forbidden', 'not_found');
""" + _append_only("probe_requests")

# Derived links record which observations a link diff compared and whether the comparison is retrospective.
M006 = """
ALTER TABLE claim_links ADD COLUMN from_observation_id TEXT REFERENCES claim_observations(observation_id);
ALTER TABLE claim_links ADD COLUMN to_observation_id TEXT REFERENCES claim_observations(observation_id);
ALTER TABLE claim_links ADD COLUMN from_observed_at TEXT;
ALTER TABLE claim_links ADD COLUMN to_observed_at TEXT;
ALTER TABLE claim_links ADD COLUMN retrospective_comparison INTEGER;
"""

# Rolling claim-history window (2026-11-12). Evidence about what one index acquisition established, recorded when
# the index is captured, and retrievals by number of claims absent from a complete index. Both append-only; no
# existing table changes. Per-claim visibility is derived from these plus existing evidence (visibility.py).
RECHECK_OUTCOMES = ("retrieved", "mismatch", "invalid", "forbidden", "forbidden_unconfirmed", "not_found",
                    "auth_error", "rate_limited", "http_error", "network_error")
M007 = """
CREATE TABLE index_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL UNIQUE REFERENCES capture_runs(run_id),
    scope TEXT NOT NULL,
    response_id TEXT NOT NULL UNIQUE REFERENCES raw_responses(response_id),
    retrieved_at TEXT NOT NULL,
    acquisition TEXT NOT NULL,
    http_method TEXT NOT NULL,
    endpoint_host TEXT NOT NULL,
    endpoint_path TEXT NOT NULL,
    query_keys TEXT NOT NULL,
    top_level_keys TEXT NOT NULL,
    pagination TEXT NOT NULL CHECK (pagination IN ('none_observed','indicated')),
    entry_count INTEGER NOT NULL,
    distinct_claim_count INTEGER NOT NULL,
    duplicate_entry_count INTEGER NOT NULL,
    invalid_entry_count INTEGER NOT NULL,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete','incomplete','undetermined')),
    completeness_basis TEXT NOT NULL,
    comparability_key TEXT NOT NULL,
    evaluator_version TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX index_snapshots_scope ON index_snapshots(scope, retrieved_at);

CREATE TABLE direct_retrievals (
    retrieval_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('absent_from_complete_index')),
    absent_snapshot_id TEXT NOT NULL REFERENCES index_snapshots(snapshot_id),
    requested_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('retrieved','mismatch','invalid','forbidden','forbidden_unconfirmed',
        'not_found','auth_error','rate_limited','http_error','network_error')),
    http_status INTEGER,
    response_id TEXT REFERENCES raw_responses(response_id),
    failed_response_id TEXT REFERENCES failed_responses(response_id),
    error TEXT
);
CREATE INDEX direct_retrievals_claim ON direct_retrievals(scope, claim_number, requested_at);
""" + _append_only("index_snapshots") + _append_only("direct_retrievals")

# EOB/SHP documents (2026-11-12), from observed portal traffic: the my-eobs listing and v3 eob-document (JSON
# wrapping a base64 PDF, addressed by X-ClaimNumber). Bytes are content-addressed files under documents/; rows are
# append-only. A retrieval belongs to a capture run (requested) or to an ingested discovery session (observed).
DOCUMENT_OUTCOMES = ("stored", "http_error", "invalid_json", "no_document", "invalid_base64", "not_pdf",
                     "pdf_incomplete", "network_error")
M008 = """
CREATE TABLE document_contents (
    content_sha256 TEXT PRIMARY KEY,
    size_bytes INTEGER NOT NULL,
    media_type TEXT NOT NULL,
    archive_path TEXT NOT NULL UNIQUE,
    pdf_header INTEGER NOT NULL CHECK (pdf_header IN (0,1)),
    pdf_eof_marker INTEGER NOT NULL CHECK (pdf_eof_marker IN (0,1)),
    first_stored_at TEXT NOT NULL
);

CREATE TABLE document_listings (
    listing_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_method TEXT NOT NULL,
    http_status INTEGER,
    url TEXT NOT NULL,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    content_sha256 TEXT REFERENCES document_contents(content_sha256),
    parse_error TEXT,
    entry_count INTEGER,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete','incomplete','undetermined')),
    completeness_basis TEXT NOT NULL,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL))
);
CREATE INDEX document_listings_scope ON document_listings(scope, retrieved_at);

CREATE TABLE document_listing_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL REFERENCES document_listings(listing_id),
    position INTEGER NOT NULL,
    portal_document_id TEXT,
    claim_number TEXT,
    statement_date TEXT,
    service_from_date TEXT,
    service_to_date TEXT,
    entry_canonical_sha256 TEXT NOT NULL,
    entry_json TEXT NOT NULL,
    UNIQUE (listing_id, position)
);
CREATE INDEX document_listing_entries_claim ON document_listing_entries(claim_number);

CREATE TABLE document_retrievals (
    retrieval_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    claim_number TEXT,
    claim_number_basis TEXT NOT NULL,
    listing_id TEXT REFERENCES document_listings(listing_id),
    portal_document_id TEXT,
    category TEXT NOT NULL CHECK (category IN ('EOB','SHP','unknown')),
    portal_naming TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    retrieved_at TEXT,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_method TEXT NOT NULL,
    http_status INTEGER,
    url TEXT NOT NULL,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    response_sha256 TEXT REFERENCES document_contents(content_sha256),
    document_sha256 TEXT REFERENCES document_contents(content_sha256),
    outcome TEXT NOT NULL CHECK (outcome IN ('stored','http_error','invalid_json','no_document','invalid_base64',
        'not_pdf','pdf_incomplete','network_error')),
    content_relation TEXT CHECK (content_relation IN ('first','identical_to_previous','differs_from_previous')),
    error TEXT,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL)),
    CHECK ((outcome = 'stored') = (document_sha256 IS NOT NULL))
);
CREATE INDEX document_retrievals_claim ON document_retrievals(scope, claim_number, requested_at);

-- Read-only convenience for consumers: every supported claim/document association, with its basis.
CREATE VIEW document_claim_associations AS
    SELECT l.scope, e.claim_number, e.portal_document_id, 'listing_entry' AS basis, l.listing_id,
           NULL AS retrieval_id, NULL AS document_sha256, l.retrieved_at AS observed_at
    FROM document_listing_entries e JOIN document_listings l ON l.listing_id = e.listing_id
    WHERE e.claim_number IS NOT NULL
    UNION ALL
    SELECT r.scope, r.claim_number, r.portal_document_id, 'retrieved_by_claim_number' AS basis, r.listing_id,
           r.retrieval_id, r.document_sha256, r.retrieved_at AS observed_at
    FROM document_retrievals r WHERE r.outcome = 'stored' AND r.claim_number IS NOT NULL;
""" + "".join(_append_only(t) for t in ("document_contents", "document_listings", "document_listing_entries",
                                         "document_retrievals"))

# Operator-supplied claim numbers (2026-11-23): numbers the operator took from paper EOBs or provider records and
# asked the portal for by number, to learn whether claims past the search window can still be retrieved. Each row is
# one supplied number in one run, with where the operator got it. A 403 is "forbidden" only when a control request
# for the claims index right after it succeeded (control_response_id) and a request for the detail of a claim already
# captured in that run then returned that claim (detail_control_response_id, detail_control_claim_number): the portal
# refused one claim while serving another over the same login. Otherwise "forbidden_unconfirmed".
LOOKUP_OUTCOMES = ("retrieved", "mismatch", "invalid", "already_observed", "forbidden", "forbidden_unconfirmed",
                   "not_found", "auth_error", "rate_limited", "http_error", "network_error")
M009 = """
CREATE TABLE operator_lookups (
    lookup_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES capture_runs(run_id),
    segment_id TEXT NOT NULL REFERENCES capture_segments(segment_id),
    scope TEXT NOT NULL,
    claim_number TEXT NOT NULL,
    source TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN (""" + ",".join(f"'{o}'" for o in LOOKUP_OUTCOMES) + """)),
    http_status INTEGER,
    response_id TEXT REFERENCES raw_responses(response_id),
    failed_response_id TEXT REFERENCES failed_responses(response_id),
    control_response_id TEXT REFERENCES raw_responses(response_id),
    detail_control_claim_number TEXT,
    detail_control_response_id TEXT REFERENCES raw_responses(response_id),
    error TEXT
);
CREATE INDEX operator_lookups_claim ON operator_lookups(scope, claim_number, requested_at);
""" + _append_only("operator_lookups")

# Placeholder the runner replaces with PRAGMA schema_version + 1 (a writable_schema edit must bump it).
NEXT_SCHEMA_VERSION = "__NEXT_SCHEMA_VERSION__"

_RUN_STATUS_CHECK_V1 = "CHECK (status IN ('running','complete','incomplete','interrupted','failed'))"
_RUN_STATUS_CHECK_V10 = "CHECK (status IN ('running','complete','incomplete','interrupted','failed','lookups_only'))"

# Widen capture_runs.status in place, by SQLite's documented writable_schema procedure for constraint-only changes
# (https://sqlite.org/lang_altertable.html#otheralter): no stored row changes and every existing row satisfies the
# wider CHECK. A table rebuild is not possible inside the runner's transaction with foreign keys on (22 tables
# reference capture_runs). The last statement aborts the migration (malformed JSON) if the CHECK text did not match.
M010 = f"""
PRAGMA writable_schema = ON;
UPDATE sqlite_master SET sql = replace(sql, "{_RUN_STATUS_CHECK_V1}", "{_RUN_STATUS_CHECK_V10}")
 WHERE type = 'table' AND name = 'capture_runs';
PRAGMA schema_version = {NEXT_SCHEMA_VERSION};
PRAGMA writable_schema = OFF;
SELECT CASE WHEN (SELECT instr(sql, 'lookups_only') FROM sqlite_master WHERE type = 'table'
                  AND name = 'capture_runs') = 0 THEN json('capture_runs status CHECK not widened') END;
"""

# Authorizations & Referrals (observed 2026-12-06): the page's
# one listing request (v3 my-authorizations-and-referrals) and, for medical authorizations, the decision letter it
# offers (v1 my-authorization-document?medhokID-rxCaseNum=<medhokId>, JSON wrapping a base64 PDF in encodedDoc).
# Bytes go to the existing content-addressed document_contents. Portal strings (dates included) are stored as given.
AUTH_SECTIONS = ("medical_authorization", "medical_referral", "pharmacy_authorization")
M011 = """
CREATE TABLE auth_listings (
    listing_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_method TEXT NOT NULL,
    http_status INTEGER,
    url TEXT NOT NULL,
    api_version TEXT,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    content_sha256 TEXT REFERENCES document_contents(content_sha256),
    parse_error TEXT,
    entry_count INTEGER,
    sections_available TEXT NOT NULL,
    sections_unavailable TEXT NOT NULL,
    completeness TEXT NOT NULL CHECK (completeness IN ('complete','incomplete','undetermined')),
    completeness_basis TEXT NOT NULL,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL))
);
CREATE INDEX auth_listings_scope ON auth_listings(scope, retrieved_at);

CREATE TABLE auth_listing_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id TEXT NOT NULL REFERENCES auth_listings(listing_id),
    section TEXT NOT NULL CHECK (section IN ('medical_authorization','medical_referral','pharmacy_authorization')),
    position INTEGER NOT NULL,
    authorization_number TEXT,
    medhok_id TEXT,
    member_suffix TEXT,
    status TEXT,
    approved_from TEXT,
    approved_to TEXT,
    decision_date TEXT,
    intake_source TEXT,
    entry_canonical_sha256 TEXT NOT NULL,
    entry_json TEXT NOT NULL,
    UNIQUE (listing_id, section, position)
);
CREATE INDEX auth_listing_entries_number ON auth_listing_entries(authorization_number);

CREATE TABLE auth_letter_retrievals (
    retrieval_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    section TEXT NOT NULL CHECK (section IN ('medical_authorization','medical_referral','pharmacy_authorization')),
    authorization_number TEXT,
    medhok_id TEXT NOT NULL,
    listing_id TEXT REFERENCES auth_listings(listing_id),
    requested_at TEXT NOT NULL,
    retrieved_at TEXT,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_method TEXT NOT NULL,
    http_status INTEGER,
    url TEXT NOT NULL,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    response_sha256 TEXT REFERENCES document_contents(content_sha256),
    document_sha256 TEXT REFERENCES document_contents(content_sha256),
    outcome TEXT NOT NULL CHECK (outcome IN ('stored','http_error','invalid_json','no_document','invalid_base64',
        'not_pdf','pdf_incomplete','network_error')),
    content_relation TEXT CHECK (content_relation IN ('first','identical_to_previous','differs_from_previous')),
    error TEXT,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL)),
    CHECK ((outcome = 'stored') = (document_sha256 IS NOT NULL))
);
CREATE INDEX auth_letter_retrievals_medhok ON auth_letter_retrievals(scope, medhok_id, requested_at);
""" + "".join(_append_only(t) for t in ("auth_listings", "auth_listing_entries", "auth_letter_retrievals"))


# Pharmacy prior-authorization letters (observed 2026-12-14):
# the documents list (my-prior-auth-rx-docs, JSON) and each listed PDF, fetched from a signed storage URL with no
# portal credentials. The signed URL is never stored; url columns hold scheme, host and path only.
M012 = """
CREATE TABLE auth_rx_document_lists (
    list_id TEXT PRIMARY KEY,
    run_id TEXT REFERENCES capture_runs(run_id),
    segment_id TEXT REFERENCES capture_segments(segment_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    listing_id TEXT REFERENCES auth_listings(listing_id),
    authorization_number TEXT NOT NULL,
    member_suffix TEXT,
    requested_at TEXT NOT NULL,
    retrieved_at TEXT,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_status INTEGER,
    url TEXT NOT NULL,
    request_metadata TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    content_sha256 TEXT REFERENCES document_contents(content_sha256),
    parse_error TEXT,
    document_count INTEGER,
    error TEXT,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL))
);
CREATE INDEX auth_rx_document_lists_auth ON auth_rx_document_lists(scope, authorization_number, requested_at);

CREATE TABLE auth_rx_document_retrievals (
    retrieval_id TEXT PRIMARY KEY,
    list_id TEXT NOT NULL REFERENCES auth_rx_document_lists(list_id),
    run_id TEXT REFERENCES capture_runs(run_id),
    discovery_session TEXT,
    scope TEXT NOT NULL,
    authorization_number TEXT NOT NULL,
    position INTEGER NOT NULL,
    doc_name TEXT,
    doc_title TEXT,
    listed_size INTEGER,
    url_expiry TEXT,
    requested_at TEXT NOT NULL,
    retrieved_at TEXT,
    acquisition TEXT NOT NULL CHECK (acquisition IN ('observed','requested')),
    http_status INTEGER,
    url TEXT NOT NULL,
    response_metadata TEXT NOT NULL,
    response_sha256 TEXT REFERENCES document_contents(content_sha256),
    document_sha256 TEXT REFERENCES document_contents(content_sha256),
    size_matches_listed INTEGER CHECK (size_matches_listed IN (0,1)),
    outcome TEXT NOT NULL CHECK (outcome IN ('stored','http_error','not_pdf','pdf_incomplete','size_mismatch',
        'no_url','network_error')),
    content_relation TEXT CHECK (content_relation IN ('first','identical_to_previous','differs_from_previous')),
    error TEXT,
    CHECK ((run_id IS NULL) != (discovery_session IS NULL)),
    CHECK ((outcome = 'stored') = (document_sha256 IS NOT NULL))
);
CREATE INDEX auth_rx_document_retrievals_auth ON auth_rx_document_retrievals(scope, authorization_number, doc_title);
""" + "".join(_append_only(t) for t in ("auth_rx_document_lists", "auth_rx_document_retrievals"))


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "evidence_core", M001, "Capture runs, login sessions, raw and failed responses, request log,"
              " audit log.", "0.1"),
    Migration(2, "claim_history", M002, "Index entries, claim versions, observations, service lines, field-level"
              " changes, validation issues.", "0.1"),
    Migration(3, "manifests_documents_membership", M003, "Run manifests, EOB document register, claims-index"
              " membership changes.", "0.1"),
    Migration(4, "reprocessing_links", M004, "Adds derived tables linking reprocessed medical claims across claim"
              " numbers (claim_keys, claim_links, claim_link_changes). No evidence table changes.", "0.2"),
    Migration(5, "predecessor_probe", M005, "Adds probe_requests, the evidence table for the opt-in predecessor"
              " probe. No existing table changes.", "0.2"),
    Migration(6, "link_comparison_times", M006, "Adds to the derived claim_links table the observations each link"
              " compared, their times and a retrospective-comparison flag. No evidence table changes.", "0.2"),
    Migration(7, "index_visibility", M007, "Adds index_snapshots (what each acquired claims index established:"
              " completeness, pagination, comparability) and direct_retrievals (retrievals by number of claims"
              " absent from a complete index). Both append-only. No existing table changes.", "0.3"),
    Migration(8, "documents", M008, "Adds EOB/SHP document evidence: content-addressed document_contents, the"
              " my-eobs listings and their entries, document retrievals, and a read-only association view. All"
              " append-only. No existing table changes.", "0.3"),
    Migration(9, "operator_lookups", M009, "Adds operator_lookups: claim numbers the operator supplied (from paper"
              " EOBs or provider records) and requested by number, with the source of each number and the outcome."
              " Append-only. No existing table changes.", "0.4"),
    Migration(10, "lookups_only_status", M010, "Adds the run status lookups_only: a capture --lookups-only run that"
              " archived the index and the supplied numbers as asked, and deliberately requested no listed claim."
              " Widens the capture_runs status CHECK in place; no stored row changes.", "0.4"),
    Migration(11, "authorizations", M011, "Adds Authorizations & Referrals evidence: the page's listing"
              " (auth_listings, auth_listing_entries) and medical decision-letter retrievals (auth_letter_retrievals),"
              " with bytes in document_contents. All append-only. No existing table changes.", "0.4"),
    Migration(12, "pharmacy_letters", M012, "Adds pharmacy prior-authorization letters: each documents list"
              " (auth_rx_document_lists) and each listed PDF fetched (auth_rx_document_retrievals), with bytes in"
              " document_contents. All append-only. No existing table changes.", "0.4"),
)

LATEST_VERSION = MIGRATIONS[-1].version


def pending(conn: sqlite3.Connection) -> list[Migration]:
    v = current_version(conn)
    return [m for m in MIGRATIONS if m.version > v]


def current_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection, target: int | None = None) -> list[int]:
    """Apply pending migrations up to ``target`` (default: latest). Returns versions applied."""
    target = LATEST_VERSION if target is None else target
    version = current_version(conn)
    if version > LATEST_VERSION:
        raise SchemaTooNewError(
            f"database schema version {version} is newer than this collector supports ({LATEST_VERSION})"
        )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
        " applied_at TEXT NOT NULL)"
    )
    applied: list[int] = []
    for m in MIGRATIONS:
        if m.version <= version or m.version > target:
            continue
        # executescript() commits implicitly, so wrap the script in its own transaction text.
        sql = m.sql
        if NEXT_SCHEMA_VERSION in sql:
            sql = sql.replace(NEXT_SCHEMA_VERSION, str(conn.execute("PRAGMA schema_version").fetchone()[0] + 1))
        try:
            conn.executescript(
                "BEGIN IMMEDIATE;\n"
                + sql
                + f"\nINSERT INTO schema_migrations(version, name, applied_at) VALUES ({m.version}, '{m.name}',"
                f" '{now_iso()}');\nPRAGMA user_version = {m.version};\nCOMMIT;"
            )
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        applied.append(m.version)
    return applied
