"""Rolling claim-history window: index snapshots, absence, reappearance, rechecks. Synthetic data only.

Every assertion is about what the archive may claim: absence only against a complete, comparable index of the same
scope; never deletion; earlier evidence untouched.
"""

import random

import synthetic as syn
from fakes import FakePortal, Reply, factory

from bcbsma_archive import reports, visibility
from bcbsma_archive.collector import Collector
from bcbsma_archive.config import load_settings
from bcbsma_archive.migrations import migrate

A, B, C = "100260101000100", "100260102000200", "100260103000300"


def _portal(claims, extra_index=None, details=None, index_entries=None):
    doc = syn.index_doc(index_entries if index_entries is not None else [syn.index_entry(c) for c in claims])
    doc.update(extra_index or {})
    all_details = {c: syn.dumps(syn.detail(c)) for c in (A, B, C)}
    all_details.update(details or {})
    return FakePortal(syn.dumps(doc), all_details)


def _run(conn, fs, settings, portal, **kw):
    return Collector(conn, fs, settings, factory(portal), rng=random.Random(1), **kw).capture()


def _vis(conn, scope="default", **kw):
    return {v.claim_number: v for v in visibility.scope_visibility(conn, scope, **kw)}


def _evidence_state(conn):
    """Everything recorded about earlier observations; must never change when a claim leaves the index."""
    return (conn.execute("SELECT * FROM claim_observations ORDER BY rowid").fetchall(),
            conn.execute("SELECT * FROM claim_versions ORDER BY rowid").fetchall(),
            conn.execute("SELECT * FROM claim_changes ORDER BY rowid").fetchall(),
            conn.execute("SELECT response_id, raw_sha256 FROM raw_responses ORDER BY rowid").fetchall())


def test_index_snapshot_recorded_complete_for_unpaged_validated_index(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    s = conn.execute("SELECT * FROM index_snapshots").fetchone()
    assert s["completeness"] == "complete" and s["pagination"] == "none_observed"
    assert s["distinct_claim_count"] == 2 and s["query_keys"] == "[]"
    assert "single unpaged response" in s["completeness_basis"]


def test_claim_present_in_two_consecutive_snapshots(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    _run(conn, fs, settings, _portal([A, B]))
    v = _vis(conn)
    assert v[A].index_state == "observed_in_index" and v[A].summary == "listed" and not v[A].events
    t = visibility.index_transitions(conn, "default")
    assert t[1]["comparison"] == "complete and comparable" and t[1]["continuously_listed"] == 2
    assert t[1]["newly_absent"] == 0


def test_claim_absent_after_complete_comparable_index_keeps_all_history(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    before = _evidence_state(conn)
    _run(conn, fs, settings, _portal([B, C]))
    v = _vis(conn)[A]
    assert v.index_state == "not_observed_in_index"
    assert v.first_complete_absence_at is not None and v.last_index_observed_at < v.first_complete_absence_at
    assert v.summary == "absent_from_index_retrieval_untested"
    # Earlier evidence is unchanged; the archived observation is still the claim's latest state.
    after = _evidence_state(conn)
    assert [tuple(r) for r in after[1]] == [tuple(r) for r in before[1]]
    assert [tuple(r) for r in after[0]][: len(before[0])] == [tuple(r) for r in before[0]]
    h = reports.claim_history(conn, A)
    assert len(h["observations"]) == 1 and h["versions"][0]["claim_status"] is not None
    assert visibility.index_transitions(conn, "default")[1]["newly_absent"] == 1


def test_absence_during_incomplete_index_is_not_reported(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    _run(conn, fs, settings, _portal([B, C], extra_index={"nextPageToken": "x"}))
    snap = conn.execute("SELECT completeness, pagination FROM index_snapshots ORDER BY recorded_at DESC").fetchone()
    assert tuple(snap) == ("undetermined", "indicated")
    v = _vis(conn)[A]
    assert v.index_state == "index_incomplete" and v.summary == "visibility_unresolved"
    assert v.first_complete_absence_at is None
    assert visibility.index_transitions(conn, "default")[1]["newly_absent"] is None


def test_entry_without_claim_number_makes_index_undetermined(conn, fs, settings):
    entries = [syn.index_entry(B), dict(syn.index_entry(C), claimNumber=None)]
    _run(conn, fs, settings, _portal([A, B]))
    _run(conn, fs, settings, _portal([], index_entries=entries))
    assert _vis(conn)[A].index_state == "index_incomplete"


def test_duplicate_entries_are_enumerated_once_and_index_stays_complete(conn, fs, settings):
    entries = [syn.index_entry(A), syn.index_entry(A), syn.index_entry(B)]
    _run(conn, fs, settings, _portal([], index_entries=entries))
    s = conn.execute("SELECT * FROM index_snapshots").fetchone()
    assert (s["entry_count"], s["distinct_claim_count"], s["duplicate_entry_count"]) == (3, 2, 1)
    assert s["completeness"] == "complete"


def test_claim_reappears(conn, fs, settings):
    for claims in ([A, B], [B], [A, B]):
        _run(conn, fs, settings, _portal(claims))
    v = _vis(conn)[A]
    assert v.index_state == "observed_in_index" and v.reappearances == 1
    assert [e["event"] for e in v.events] == ["absent_from_complete_index", "reappeared"]
    assert visibility.index_transitions(conn, "default")[2]["reappeared"] == 1


def test_absent_in_one_scope_present_in_another(conn, fs, settings, archive_root):
    other = load_settings(archive_root, {"scope": "member2", "request_interval_seconds": 1.0,
                                         "request_jitter_seconds": 0.0})
    _run(conn, fs, settings, _portal([A, B]))
    _run(conn, fs, other, _portal([A, B]))
    _run(conn, fs, settings, _portal([B]))
    _run(conn, fs, other, _portal([A, B]))
    assert _vis(conn, "default")[A].index_state == "not_observed_in_index"
    assert _vis(conn, "member2")[A].index_state == "observed_in_index"


def test_mass_absence_is_not_comparable(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    _run(conn, fs, settings, _portal([C]))  # 2 of 3 missing > 50%
    v = _vis(conn)[A]
    assert v.index_state == "index_not_comparable" and v.summary == "visibility_unresolved"
    assert visibility.index_transitions(conn, "default")[1]["comparison"].startswith("not compared")


def test_failed_index_request_then_successful_retry_is_complete(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    p = _portal([B])
    p.index_body, observed = None, p.index_body  # no observed index: the collector requests it
    p.script(None, Reply(status=503, body=b"busy"), Reply(body=observed))
    _run(conn, fs, settings, p)
    assert _vis(conn)[A].index_state == "not_observed_in_index"


def test_absent_from_search_but_directly_retrievable(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    before = _evidence_state(conn)
    p = _portal([B])
    _run(conn, fs, settings, p, recheck_absent=True)
    assert ("claim-details", A) in p.requests
    d = conn.execute("SELECT * FROM direct_retrievals").fetchone()
    assert d["claim_number"] == A and d["outcome"] == "retrieved" and d["response_id"] is not None
    v = _vis(conn)[A]
    assert v.index_state == "not_observed_in_index" and v.summary == "absent_from_index_still_retrievable"
    after = _evidence_state(conn)
    assert [tuple(r) for r in after[1]] == [tuple(r) for r in before[1]]  # same content: no new version
    run = conn.execute("SELECT * FROM capture_runs ORDER BY started_at DESC").fetchone()
    assert run["status"] == "complete" and run["expected_claim_count"] == 1 and run["successful_claim_count"] == 1


def test_recheck_failure_is_preserved_and_backed_off(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    p = _portal([B])
    p.details.pop(A)  # 404
    _run(conn, fs, settings, p, recheck_absent=True)
    d = conn.execute("SELECT * FROM direct_retrievals").fetchone()
    assert d["outcome"] == "not_found" and d["http_status"] == 404 and d["failed_response_id"] is not None
    v = _vis(conn)[A]
    assert v.retrieval_state == "direct_retrieval_failed" and "404" in v.last_direct_failure_reason
    assert v.summary == "absent_from_index_retrieval_failing"
    assert v.first_direct_failure_after_success_at > v.last_direct_success_at
    # Within the backoff window the claim is not requested again.
    p2 = _portal([B])
    _run(conn, fs, settings, p2, recheck_absent=True)
    assert ("claim-details", A) not in p2.requests
    assert conn.execute("SELECT COUNT(*) FROM direct_retrievals").fetchone()[0] == 1


def test_two_consecutive_403_on_recheck_stop_and_stay_unconfirmed(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    p = _portal([C])
    p.details.pop(A)
    p.details.pop(B)
    p.script(A, Reply(status=403, body=b"{}"))
    p.script(B, Reply(status=403, body=b"{}"))
    # 2 of 3 missing would be mass absence at 0.5; widen the guard for this test.
    s = load_settings(settings.archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0,
                                              "visibility_mass_absence_fraction": 0.9})
    _run(conn, fs, s, p, recheck_absent=True)
    rows = [r[0] for r in conn.execute("SELECT outcome FROM direct_retrievals ORDER BY requested_at")]
    assert rows == ["forbidden_unconfirmed", "forbidden_unconfirmed"]


def test_recheck_needs_a_complete_index_of_this_run(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    p = _portal([B], extra_index={"totalPages": 2})
    _run(conn, fs, settings, p, recheck_absent=True)
    assert ("claim-details", A) not in p.requests
    assert conn.execute("SELECT COUNT(*) FROM direct_retrievals").fetchone()[0] == 0


def test_recheck_is_capped(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    s = load_settings(settings.archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0,
                                              "recheck_max_requests": 1, "visibility_mass_absence_fraction": 0.9})
    p = _portal([C])
    _run(conn, fs, s, p, recheck_absent=True)
    assert conn.execute("SELECT COUNT(*) FROM direct_retrievals").fetchone()[0] == 1


def test_reprocessed_successor_does_not_mark_predecessor_absent_or_closed(conn, fs, settings):
    pred, succ = "100260101000100", "100260101000101"
    _run(conn, fs, settings, _portal([pred, B], details={pred: syn.dumps(syn.detail(pred))}))
    _run(conn, fs, settings, _portal([pred, succ, B], details={succ: syn.dumps(syn.detail(succ))}))
    v = _vis(conn)
    assert v[pred].index_state == "observed_in_index" and v[succ].index_state == "observed_in_index"


def test_runs_before_schema_7_are_evaluated_retrospectively(tmp_path, monkeypatch):
    from bcbsma_archive.archive import ArchiveFS
    from bcbsma_archive.db import connect

    s = load_settings(tmp_path / "a", {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0})
    conn = connect(s.db_path, apply_migrations=False)
    migrate(conn, target=6)
    fs = ArchiveFS(s.archive_root)
    fs.ensure_layout()
    for claims in ([A, B], [B]):
        Collector(conn, fs, s, factory(_portal(claims)), rng=random.Random(1), run_linker=False).capture()
    migrate(conn)
    assert conn.execute("SELECT COUNT(*) FROM index_snapshots").fetchone()[0] == 0  # nothing inserted retroactively
    snaps = visibility.snapshots(conn, "default")
    assert [x.basis for x in snaps] == ["retrospective", "retrospective"]
    assert all(x.completeness == "complete" for x in snaps)
    assert _vis(conn)[A].index_state == "not_observed_in_index"
    conn.close()


def test_manifest_and_verify_cover_snapshot_and_rechecks(conn, fs, settings):
    import json

    from bcbsma_archive.verify import verify_run

    _run(conn, fs, settings, _portal([A, B]))
    res = _run(conn, fs, settings, _portal([B]), recheck_absent=True)
    m = json.loads(fs.read(conn.execute("SELECT archive_path FROM run_manifests WHERE run_id = ? ORDER BY manifest_id"
                                        " DESC", (res.run_id,)).fetchone()[0]))
    assert m["index_snapshot"]["completeness"] == "complete"
    assert [d["outcome"] for d in m["direct_retrievals"]] == ["retrieved"]
    assert verify_run(conn, fs, res.run_id).ok
    # Tampering with the recorded completeness is caught by re-evaluating the preserved index body.
    conn.execute("DROP TRIGGER index_snapshots_no_update")
    conn.execute("UPDATE index_snapshots SET completeness = 'undetermined' WHERE run_id = ?", (res.run_id,))
    kinds = {p.kind for p in verify_run(conn, fs, res.run_id).problems}
    assert "index_snapshot_reevaluation_differs" in kinds


def test_cli_visibility_report_and_claim(conn, fs, settings, archive_root, capsys):
    from bcbsma_archive.cli import main

    _run(conn, fs, settings, _portal([A, B]))
    _run(conn, fs, settings, _portal([B]), recheck_absent=True)
    assert main(["--archive", str(archive_root), "report", "visibility"]) == 0
    out = capsys.readouterr().out
    assert "not evidence that BCBSMA deleted" in out and A in out and "absent_from_index_still_retrievable" in out
    assert main(["--archive", str(archive_root), "claim", A]) == 0
    out = capsys.readouterr().out
    assert "Visibility, scope default: absent_from_index_still_retrievable" in out


def test_rolling_window_never_accumulates_into_mass_absence(conn, fs, settings):
    """Each capture drops one old claim (well under the fraction), the cumulative loss far exceeds it: the oldest
    absent claim must stay 'not_observed_in_index' and remain a recheck target."""
    claims = [f"1002601010{n:05d}" for n in range(6)]
    details = {c: syn.dumps(syn.detail(c)) for c in claims}
    for k in range(5):  # indexes list claims[k:], so after 4 steps 4 of the first index's 6 claims are gone
        p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c) for c in claims[k:]])), details)
        Collector(conn, fs, settings, factory(p), rng=random.Random(1)).capture()
    v = _vis(conn)
    assert v[claims[0]].index_state == "not_observed_in_index"
    assert all(v[c].index_state == "not_observed_in_index" for c in claims[:4])
    t = visibility.index_transitions(conn, "default")
    assert [r["newly_absent"] for r in t[1:]] == [1, 1, 1, 1]
    run_id = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    targets, _ = visibility.recheck_targets(conn, run_id, "default", 0.5, 168, "2099-01-01T00:00:00+00:00")
    assert {c for c, _ in targets} == set(claims[:4])


def test_partial_index_between_full_ones_is_not_a_baseline(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B, C]))
    _run(conn, fs, settings, _portal([C]))        # mass absence: suspect, not trusted
    _run(conn, fs, settings, _portal([A, B, C]))  # back to normal
    t = visibility.index_transitions(conn, "default")
    assert t[1]["comparison"].startswith("not compared") and t[2]["comparison"] == "complete and comparable"
    assert t[2]["newly_absent"] == 0 and t[2]["newly_listed"] == 0 and t[2]["compared_with"] == t[0]["run_id"]
    v = _vis(conn)[A]
    assert v.index_state == "observed_in_index" and v.reappearances == 0


def test_diff_labels_recheck_observations(conn, fs, settings):
    _run(conn, fs, settings, _portal([A, B]))
    _run(conn, fs, settings, _portal([B]))                       # A gone, not requested
    _run(conn, fs, settings, _portal([B]), recheck_absent=True)  # A requested by number
    runs = [r[0] for r in conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at")]
    d = reports.diff_runs(conn, runs[1], runs[2])
    assert d["observed_by_recheck"] == [A] and A not in d["observed_only_in_to"]
