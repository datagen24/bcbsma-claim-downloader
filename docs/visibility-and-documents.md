# Claim visibility, EOB/SHP documents and retention risk

Added in 0.3 (schemas 7 and 8).

**Principle:** a claim that stops appearing in the portal's claims search has changed in *observed portal
visibility*. Nothing about its earlier observations, versions, amounts or links changes, and the archive never
says BCBSMA deleted, closed or reversed it.

## What is verified about the portal, and what is assumed

| Verified (live traffic, 2026-11-10..12) | Assumed or unknown |
|---|---|
| The claims index is one unpaged JSON response; the portal sends no date filter | What date governs the window, and how it is computed |
| One claim left the index between two complete captures, its service date then 728 and 730 days old (ET); no claim with an equal or earlier service date stayed listed; claims with earlier received/completed/processed dates did | That this is a rule, its day vs month reading, inclusiveness, timezone |
| The SHP page lists statements via `GET …/v1/my-eobs`; a document is `GET …/v3/eob-document` with `X-ClaimNumber` = the listing's `claimID`, returning `{"eobDocument": base64 PDF}` | Whether a "claims page EOB" is a different document (no request was ever observed from that route) |
| The same claim's PDF was byte-identical across two sessions; two claims sharing a statement returned identical bytes | Whether documents are ever regenerated or revised |
| The listed claims are exactly those whose details carry a non-null `eobContractId` | That `eobContractId` is what the portal uses to decide document availability |
| — | Whether a document stays listed after its claim leaves search (the one disappeared claim carried the indicator and was not listed afterwards; no earlier listing exists) |

## Visibility model

Each acquired index is an **index snapshot**: complete for its declared query only if it is one unpaged response,
parsed and validated, with no pagination-like fields and a claim number on every entry. Two snapshots are
**comparable** only with the same scope label, request shape and response shape. An index missing more than
`visibility_mass_absence_fraction` (default 0.5) of the claims listed by the *previous trusted* index (complete, same
shape, not itself suspect) is treated as a different view or a partial response: nothing is read as absent from it,
and it is never used as a baseline. The test is step by step, so the rolling window's gradual losses never add up
to "not comparable". Scope labels are the
operator's: the request carries nothing that tells two member views apart.

Per claim, two independent dimensions (`bcbsma claim <n>`, `bcbsma report visibility`):

| Index dimension | Meaning |
|---|---|
| `observed_in_index` | listed in the latest index of the scope |
| `not_observed_in_index` | absent from the latest index, which is complete and comparable with the last one that listed it |
| `index_incomplete` | absent, but the latest index did not establish completeness |
| `index_not_comparable` | absent, but the latest index is not comparable (shape changed, or mass absence) |
| `never_listed` | known only by retrieval (e.g. probe-recovered) |

| Retrieval dimension | Meaning |
|---|---|
| `direct_retrieval_succeeded` | the last claim-specific retrieval by number returned the claim |
| `direct_retrieval_failed` | a claim-specific failure (403/404/other HTTP error, wrong claim, unusable body) came after the last success; the reason is kept |
| `not_attempted` | — |

Network errors, 401 and 429 are not claim failures. Summary labels combine the two for convenience:
`listed`, `absent_from_index_still_retrievable`, `absent_from_index_retrieval_failing`,
`absent_from_index_retrieval_untested`, `visibility_unresolved`, `never_listed`.

Times kept separately: last index listing, first complete absence after it, last retrieval by number, first
claim-specific failure after that, each run's own times, and the insurer's dates (values, not observation times).
A disappearance is bounded by two observations; it is never turned into an event time.

## Documents

- Bytes live once under `documents/<aa>/<sha256>.<ext>` (read-only), outside `captures/`. The JSON wrapper is the
  original response; the PDF is derived by strict base64 decoding and must start `%PDF-` and end with `%%EOF`.
- Every retrieval is a row, with its run (or ingested discovery session), request/response metadata (no secrets),
  status and outcome. A changed PDF for the same claim is `differs_from_previous`; the earlier bytes stay.
- Requests are made only for claims the listing names, oldest service first, one attempt each, capped by
  `document_max_requests`; claims stored within `document_refetch_days` are skipped.
- `verify` checks every document file's size and SHA-256, re-derives each PDF from its stored wrapper, checks
  listing entry counts, metadata, listing/scope consistency of associations, and orphan files under `documents/`.
  A matching hash shows the bytes have not changed since acquisition. It is not proof that BCBSMA produced them;
  PDF-internal metadata is never used as evidence of when BCBSMA generated a document.

## Retention risk

`bcbsma report retention` shows, per claim, a candidate boundary (configuration, default 24 months after the date
of service, the earlier of the calendar-month and 730-day readings), the days left, a tier (`within_30/60/90_days`,
`past_candidate_boundary`, `beyond_warning_window`, `undetermined`), visibility and document status, and flags
**gaps**: a document indicated or listed but not stored, inside the warning window. It also prints the bracket the
archive's own observations support, or a contradiction. Set `retention_basis = "unknown"` to compute no boundary.

```toml
# <archive>/config.toml
retention_basis = "first_date_of_service"   # or "unknown"
retention_window_months = 24
retention_warning_days = [90, 60, 30]
portal_timezone = "America/New_York"
document_max_requests = 50
document_refetch_days = 7
capture_authorizations = true          # Authorizations & Referrals listing and its decision letters
recheck_max_requests = 25
recheck_backoff_hours = 168
lookup_recheck_max_requests = 100
visibility_mass_absence_fraction = 0.5
```

### Date-based dropouts (`report absent`)

A claim missing from an index is called **date-based** when it was the oldest claim in the list (no claim still listed
has the same or an earlier service date) and the capture fell on or after its candidate boundary, give or take a day.
Each absence shows the claim's service date, its age at that capture and the boundary, and says it is consistent with
the window and not evidence of deletion. Otherwise it stays "unexplained", with the reason (older claims still
listed, or too young for the window). Every dropout observed to 2026-12-02 (730–733 days old) is
date-based.

The report also lists, per scope, the listed claims whose candidate boundary falls before the next expected capture,
estimated from the median gap between recent captures (or `--horizon-days N`). When the last capture is older than
that gap, today is used and claims already past their boundary are marked as possibly gone since.

## Operating it

```bash
uv run bcbsma capture --documents --recheck-absent   # claims, then SHPs, then rechecks of claims gone from search
uv run bcbsma capture --documents --scope partner     # each login separately, with its own scope label
uv run bcbsma capture --documents --document-refetch-days 0   # request every listed document again this run
uv run bcbsma report retention                       # what is close to the candidate boundary, and document gaps
uv run bcbsma report visibility                      # index history and claims no longer listed
uv run bcbsma report documents                       # stored documents by claim
uv run bcbsma claim <claim-number>                   # includes a visibility section
uv run bcbsma verify --all                           # includes documents
```

Discovery (no request is made by the tool; the archive database is not opened):

```bash
uv run bcbsma discover-documents --minutes 30        # log in, open documents by hand, press Enter
uv run bcbsma ingest-discovery "<archive>/discovery/<stamp>" --scope default
```

`ingest-discovery` checks the session's manifest, refuses a second ingest, records the listing and document
responses as `observed`, attributes a document to a claim only when the logged hash of its `X-ClaimNumber` equals
exactly one listed `claimID`, and checks browser downloads against the decoded responses.

A claim that has left search but is still listed by the SHP page still gets its document. A previously known claim
that has left search is never removed from any inventory; `--recheck-absent` keeps testing whether it can still be
retrieved by number (backing off after a definitive 404/403).

## Claim numbers from outside the portal (schema 9)

Claims older than the search window that were never captured (for example, from paper EOBs or provider records)
can be requested by number. The question this answers is whether the claim-detail endpoint still returns a claim
long after search stopped listing it; before schema 9 the oldest claim requested this way was 741 days past its
date of service.

```bash
uv run bcbsma capture --lookup 023123400000100 --lookup-source "hospital paper EOB dated 2024-02-01"
uv run bcbsma capture --lookup-file ~/private/provider-claims.txt --lookup-source "provider records"
uv run bcbsma capture --lookups-only --lookup-file ~/private/provider-claims.txt --lookup-source "provider records"
uv run bcbsma capture --lookups-only --recheck-lookups   # request again every claim earlier recovered by lookup
uv run bcbsma report lookups
```

The file has one claim number per line; text after the number is kept as that number's source note, and `#` starts a
comment. Keep the file outside the archive and the Dropbox folder: it is PHI. At most 25 numbers per run; use the
scope of the login the claims belong to.

The lookups run after the normal capture, only if every listed claim was observed, one request per number, no
retries. `--lookups-only` skips the listed claims' details instead: the run archives the portal's own index response
and then the lookups. When every supplied number was answered and the run verifies, its status is `lookups_only`
(schema 10), its snapshot folder is labelled `LOOKUPS-ONLY`, it exits 0 and no resume hint is printed: it did what it
was asked, and is neither a full capture (`is_complete` = 0) nor a partial one. If the lookups stop early (401, 429,
an unconfirmed 403) the run is `incomplete` with the reason. It cannot be combined with `--limit` or `--resume`, and a
`lookups_only` run cannot be resumed; a normal capture archives the listed claims. Otherwise the lookups never change the run's status or counts. A number already observed in the run is recorded as
`already_observed` and not requested again. A 403 is followed by two control requests, each sent once with no retry:
the claims index, then the detail of a claim already captured in the same run (the first listed one; in a
`--lookups-only` run, the first listed claim archived by an earlier run of this scope). Only if both
succeed, and the detail is the claim asked for, is the lookup `forbidden`: the record then shows the portal refusing
one claim and, seconds later over the same login, serving another from the same endpoint. Both control responses
are kept (`control_response_id`, `detail_control_response_id`); the detail control is preserved evidence but not a
second observation of that claim. If either control fails the lookup is `forbidden_unconfirmed`, the reason is
kept in `error`, and the lookups stop. 401 and 429 stop them too. A retrieved claim is an ordinary
observation with `listing` = `lookup`; `bcbsma claims` shows it only with `--all`, `claims.csv` always does.
A retrieved lookup claim is archived once; later runs request it again only if the number is supplied again.
Source notes are stored in the database and run manifest, so they reach the Dropbox snapshots: keep them factual
(document and date), with no commentary.

No index lists a claim recovered by lookup, so neither a normal capture nor `--recheck-absent` ever requests it
again. `--recheck-lookups` does: it requests again every claim of the scope that an earlier lookup retrieved, taking
the numbers from the archive (no file), least recently observed first, at most `lookup_recheck_max_requests` (100) per
run; the rest wait for the next run. It skips numbers supplied in the same run and numbers the run's own index lists
(the claim loop covers those). A claim whose latest lookup got a 404 or a confirmed 403 is backed off for
`recheck_backoff_hours`, as with `--recheck-absent`. Each request is an `operator_lookups` row with source
`recheck of a claim earlier recovered by lookup`, goes through the same 403 controls and stop rules, and a retrieval
is an ordinary new observation: if BCBSMA changed the claim, a new version with its field changes is recorded. With
`--lookups-only` it needs no `--lookup` or `--lookup-file`, and such a run that finished its rechecks is
`lookups_only` even when the cap left some for later (`lookup_started` records `rechecks`, `recheck_backed_off` and
`recheck_beyond_cap`).

## Authorizations & Referrals (schema 11)

The portal's Authorizations & Referrals page (`/my-authorizations-and-referrals`) is backed by one request,
`GET …/digital/user-claims/v3/my-authorizations-and-referrals`, with no query and no member identifier. It returns
three sections (`medicalAuthorizations`, `medicalReferrals`, `pharmacyAuthorizations`) plus `eligibleMembers` and
`filterIntakeSource`. A medical authorization number is the BCBSMA case number. Observed on 2026-12-06.

**Listing.** Every capture requests it once, right after the claims index (`--no-authorizations` or
`capture_authorizations = false` turns it off; `--lookups-only` skips it). The body is stored in
`document_contents` and every entry in `auth_listing_entries`. A section the portal returns as `null` (the page
then shows an error for it) is recorded as unavailable, not as empty, and the listing is `incomplete`. A failure
here is preserved and audited (`authorizations_finished`) but never changes the run's status. A resumed run does
not request it again once it has a 200 listing.

**Letters** (every capture that takes the listing; `--documents` is not needed). The page offers a decision letter
for a medical authorization whose status is approved, denied or partially approved and whose `intakeSource` is not
in `filterIntakeSource`; the tool requests exactly those, one per `medhokId`, oldest decision first, **on every
run**: `GET …/v1/my-authorization-document?medhokID-rxCaseNum=<medhokId>`. There is no refetch window, because a
letter can change without its listing entry changing. The PDF is decoded from the response's `encodedDoc` field;
the JSON response is kept as received. Both are content-addressed, so bytes identical to a stored letter are not
written again: the retrieval is still recorded (`identical_to_previous`), so each run shows the letter was checked.
A letter whose bytes differ is kept beside the earlier one (`differs_from_previous`). `document_max_requests` caps
the requests; 401 or 429 stops them, as do three failures in a row. 
**Pharmacy letters** (schema 12, every capture that takes the listing). For each pharmacy authorization the
listing marks `docAvailable`, the tool requests its documents list,
`GET …/v1/my-prior-auth-rx-docs?priorAuthNumber=<authorizationNumber>&member-suffix=<s>`, then fetches every listed
document from its signed Google Cloud Storage URL with a bare request that carries **no** portal token, cookie or
client header (observed: the page sends none either). The signed URL is never stored or logged: URL columns keep
scheme, host and path. A fetch counts as the letter only when it is a PDF (`%PDF-`, `%%EOF`) of the listed size;
anything else is kept and classified (`http_error`, `not_pdf`, `pdf_incomplete`, `size_mismatch`, `network_error`).
Same rules as medical letters: every run, identical bytes recorded but not stored again, changed bytes kept beside
the earlier ones (matched by the portal's `title` within the authorization), and a `pharmacy_letter_retrieved` hash
event per fetch. The run summary has a `pharmacy:` line.

**Hash log.** Every letter retrieval appends an `authorization_letter_retrieved` audit event, and every SHP
retrieval a `document_retrieved` event, with: `retrieval_id`, `outcome`, `http_status`, `response_sha256` (the
response exactly as received, error bodies included), `document_sha256` (the PDF decoded from it) and
`previous_document_sha256` (the last stored PDF it was compared with), plus `content_relation`. The audit log is
append-only, so this is a durable record of each comparison: a change shows as two different hashes in one event.
No claim, case or medhok number is written to the event; `retrieval_id` links to the retrieval row. The capture
output shows the same comparison, e.g. `[letter 1/4] stored, differs_from_previous (received 3f9a…, prior 1c2e…)`.

**Run summary.** After the claim lines, the capture summary (and the snapshot's run summary) compares this run's
listing with the previous listing of the same scope: authorizations newly listed (`+`), each changed field with old
and new value (`~`), authorizations listed again (`=`) and no longer listed (`-`). The claim line `Field changes`
covers claims only.

**What is verified and what is assumed.** The listing request and response shape were observed in the portal's
own traffic on 2026-12-06. The letter request (endpoint, query key, `encodedDoc`) was read from the portal's
JavaScript and confirmed by a scratch `capture --documents` on 2026-12-07: every letter the page offered came back
as a JSON body whose `encodedDoc` decoded to a complete PDF. If the portal turns out to use another
path, set `authorization_letter_url` (or `authorizations_url` for the listing) in `config.toml`; no code change
is needed for a different URL, only for a different query key or response field. A letter
response that is not that shape is kept, with outcome `invalid_json`, `no_document`, `not_pdf` or
`pdf_incomplete`, and nothing is derived from it.

**Verify** checks each listing's stored bytes, its entry count, that every entry re-derives from the stored body
(`auth_listing_derivation_mismatch`), and for each letter its metadata, that its `medhokId` was in the listing it
cites, and that the PDF re-derives from the stored response.

```bash
uv run bcbsma report authorizations            # latest state of each authorization/referral, with letters
uv run bcbsma report authorizations --changes  # first listed, field changes, no longer listed, listed again
```

"No longer listed" is a change in what the page showed, not evidence that BCBSMA withdrew anything; a listing in
which that section was unavailable says nothing either way. `ingest-discovery` and `export` do not yet cover
authorizations.
