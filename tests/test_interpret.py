"""Order-dependent claim fields and returns to earlier versions (interpretation on read). Synthetic data only."""

import random

import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive import reports
from bcbsma_archive.collector import Collector
from bcbsma_archive.interpret import ORDER_CONFIRMED, ORDER_SUSPECTED, annotate_changes, interpret_claim

A = "100260101000100"
L1, L2 = syn.service("99213"), syn.service("80053", charged=125)


def _capture(conn, fs, settings, lines, completed, progress=None):
    doc = syn.detail(A, services=lines, completedDate=completed)
    p = FakePortal(syn.dumps(syn.index_doc([syn.index_entry(A)])), {A: syn.dumps(doc)})
    Collector(conn, fs, settings, factory(p), rng=random.Random(1), progress=progress).capture()


def _changes(conn):
    return annotate_changes(conn, [dict(r) for r in conn.execute(
        "SELECT c.*, vf.version_seq AS from_seq, vt.version_seq AS to_seq FROM claim_changes c"
        " JOIN claim_versions vf ON vf.version_id = c.from_version_id"
        " JOIN claim_versions vt ON vt.version_id = c.to_version_id ORDER BY change_id")])


def _completed(rows):
    return [r for r in rows if r["json_path"] == "$.completedDate"]


def test_reorder_alone_is_only_suspected_until_the_order_returns(conn, fs, settings):
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    _capture(conn, fs, settings, [L2, L1], "2026-03-20")
    (c,) = _completed(_changes(conn))
    assert c["is_material"] == 1 and c["effective_material"] is True and c["interpretation"] == ORDER_SUSPECTED


def test_confirmed_order_dependence_and_return_to_earlier_version(conn, fs, settings, archive_root, capsys):
    msgs = []
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    _capture(conn, fs, settings, [L2, L1], "2026-03-20")
    _capture(conn, fs, settings, [L1, L2], "2026-03-24", progress=msgs.append)
    rows = _completed(_changes(conn))
    assert [(r["from_seq"], r["to_seq"]) for r in rows] == [(1, 2), (2, 3)]
    assert all(r["is_material"] == 1 for r in rows)  # the recorded diff is unchanged
    assert all(r["effective_material"] is False and r["interpretation"] == ORDER_CONFIRMED for r in rows)
    assert interpret_claim(conn, "default", A).returns_to  # version 3 == version 1
    assert any("0 material change(s), 1 following service-line order" in m and "identical to version 1" in m
               for m in msgs)
    h = reports.claim_history(conn, A)
    assert [v["same_as_version"] for v in h["versions"]] == [None, None, 1]
    run = conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at DESC").fetchone()[0]
    lines = reports.run_change_lines(conn, run)
    assert "(0 material; 1 follow service-line order, not counted)" in lines[0]
    assert any("Returned:" in ln and "1 claim(s)" in ln for ln in lines)
    from bcbsma_archive.cli import main

    assert main(["--archive", str(archive_root), "claim", A]) == 0
    out = capsys.readouterr().out
    assert "version 3 is identical in content to version 1" in out and "follows service-line order" in out


def test_diff_between_runs_marks_reorder_and_return(conn, fs, settings):
    for lines, completed in (([L1, L2], "2026-03-24"), ([L2, L1], "2026-03-20"), ([L1, L2], "2026-03-24")):
        _capture(conn, fs, settings, lines, completed)
    runs = [r[0] for r in conn.execute("SELECT run_id FROM capture_runs ORDER BY started_at")]
    d = reports.diff_runs(conn, runs[1], runs[2])
    (claim,) = d["claims"]
    assert claim["returns_to_version"] == 1
    cd = next(x for x in claim["changes"] if x["path"] == "$.completedDate")
    assert cd["is_material"] and cd["effective_material"] is False


def test_value_that_does_not_return_with_its_order_stays_material(conn, fs, settings):
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    _capture(conn, fs, settings, [L2, L1], "2026-03-20")
    _capture(conn, fs, settings, [L1, L2], "2026-03-28")  # same order as version 1, different value
    rows = _completed(_changes(conn))
    assert all(r["effective_material"] is True for r in rows)
    assert not interpret_claim(conn, "default", A).order_dependent


def test_changed_line_content_is_never_reinterpreted(conn, fs, settings):
    L1b = syn.service("99213", owed=5)
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    _capture(conn, fs, settings, [L2, L1b], "2026-03-20")
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    rows = _completed(_changes(conn))
    assert all(r["effective_material"] is True and r["interpretation"] is None for r in rows)


def test_change_without_reorder_is_untouched(conn, fs, settings):
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    _capture(conn, fs, settings, [L1, L2], "2026-03-20")
    _capture(conn, fs, settings, [L1, L2], "2026-03-24")
    rows = _completed(_changes(conn))
    assert all(r["effective_material"] is True and r["interpretation"] is None for r in rows)
    assert interpret_claim(conn, "default", A).returns_to  # still a return to version 1, stated as such
