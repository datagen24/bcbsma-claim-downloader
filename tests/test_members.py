"""Who each claim belongs to: members as BCBSMA named them in the index, shown in reports and snapshots."""

import json
import shutil
from pathlib import Path

import synthetic as syn
from fakes import FakePortal, factory

from bcbsma_archive import cli
from bcbsma_archive.config import load_settings
from bcbsma_archive.export import csv_bytes
from bcbsma_archive.reports import MemberLookup, current_claims, members, reprocessed, runs
from bcbsma_archive.snapshot import snapshot_info, verify_snapshot, write_snapshot

FIXTURE = Path(__file__).parent / "fixtures" / "v0.1.0"


def portal(claims, member):
    return FakePortal(syn.dumps(syn.index_doc([syn.index_entry(c, member=member) for c in claims])),
                      {c: syn.dumps(syn.detail(c, member=member)) for c in claims})


def scoped(archive_root, scope):
    return load_settings(archive_root, {"scope": scope, "request_interval_seconds": 1.0,
                                        "request_jitter_seconds": 0.0})


def two_people(make_collector, archive_root):
    """Spouse captured under 'default' (as the first person was in practice), subscriber under 'jordan'."""
    rs = make_collector(factory(portal(["S1", "S2"], syn.FAKE_DEPENDENT)), scoped(archive_root, "default")).capture()
    rj = make_collector(factory(portal(["J1"], syn.FAKE_MEMBER)), scoped(archive_root, "jordan")).capture()
    return rs, rj


def test_members_per_scope_from_the_index(make_collector, conn, archive_root):
    two_people(make_collector, archive_root)
    got = [(m["scope"], m["member_name"], m["member_role"], m["member_suffix"], m["claims"]) for m in members(conn)]
    assert got == [("default", "RILEY SAMPLE", "Spouse", "02", 2), ("jordan", "JORDAN SAMPLE", "Subscriber", "01", 1)]
    by_claim = {r["claim_number"]: (r["scope"], r["member_name"], r["member_role"]) for r in current_claims(conn)}
    assert by_claim == {"S1": ("default", "RILEY SAMPLE", "Spouse"), "S2": ("default", "RILEY SAMPLE", "Spouse"),
                        "J1": ("jordan", "JORDAN SAMPLE", "Subscriber")}
    assert list(current_claims(conn)[0])[:3] == ["scope", "member_name", "member_role"]
    assert [r["claim_number"] for r in current_claims(conn, member="riley")] == ["S1", "S2"]
    assert [r["claim_number"] for r in current_claims(conn, member="01")] == ["J1"]
    assert {r["scope"]: r["members"] for r in runs(conn)} == {"default": "RILEY SAMPLE (Spouse)",
                                                              "jordan": "JORDAN SAMPLE (Subscriber)"}
    header = csv_bytes(conn, "changes").decode() + csv_bytes(conn, "claims").decode()
    assert "scope,member_name,member_role,claim_number" in header


def test_unlisted_claim_falls_back_to_member_suffix(make_collector, conn, archive_root):
    """A claim recovered by the probe is never in an index; its member comes from the claim's member suffix."""
    two_people(make_collector, archive_root)
    lookup = MemberLookup(conn)
    lookup.suffix[("jordan", "P1")] = "01"
    assert lookup.of("jordan", "P1") == ("JORDAN SAMPLE", "Subscriber")
    assert lookup.of("default", "UNKNOWN") == ("RILEY SAMPLE", "Spouse")  # the scope's only member
    assert lookup.of("nobody", "UNKNOWN") == (None, None)


def test_reprocessed_rows_carry_the_member(make_collector, conn):
    base = "1002607012345"
    for claims in ({base + "00": "DENIED"}, {base + "02": "COMPLETED"}):
        entries = [dict(syn.index_entry(c, member=syn.FAKE_DEPENDENT), claimType="MEDICAL") for c in claims]
        p = FakePortal(syn.dumps(syn.index_doc(entries)),
                       {c: syn.dumps(syn.detail(c, status=s, claimType="MEDICAL", member=syn.FAKE_DEPENDENT))
                        for c, s in claims.items()})
        make_collector(factory(p)).capture()
    rep = reprocessed(conn)
    assert rep["steps"] and all(r["member_name"] == "RILEY SAMPLE" for r in rep["steps"] + rep["adjudications"])


def test_cli_shows_members(make_collector, archive_root, capsys):
    two_people(make_collector, archive_root)

    def run(*args):
        assert cli.main(["--archive", str(archive_root), *args]) == 0
        return capsys.readouterr().out

    out = run("report", "members")
    assert "RILEY SAMPLE" in out and "JORDAN SAMPLE" in out and "2 member(s)" in out
    out = run("claims")
    assert "MEMBER" in out and "RILEY SAMPLE (Spouse), scope default: 2" in out
    assert "JORDAN SAMPLE (Subscriber), scope jordan: 1" in out
    assert "MEMBER" in run("history") and "JORDAN SAMPLE (Subscriber)" in run("report", "completeness")
    assert "member (scope default): RILEY SAMPLE (Spouse)" in run("claim", "S1")
    make_collector(factory(portal(["S1", "S2"], syn.FAKE_DEPENDENT)), scoped(archive_root, "default")).capture()
    assert "member RILEY SAMPLE (Spouse)" in run("diff", "--scope", "default")


def test_snapshot_names_scope_and_members(make_collector, conn, fs, archive_root, tmp_path, capsys):
    rs, rj = two_people(make_collector, archive_root)
    snaps = tmp_path / "snaps"
    spouse = write_snapshot(conn, fs, snaps, rs.run_id)
    subscriber = write_snapshot(conn, fs, snaps, rj.run_id)
    assert spouse.name.endswith(f"_{rs.run_id[:8]}_COMPLETE-VERIFIED")  # default scope: name unchanged
    assert subscriber.name.endswith(f"_{rj.run_id[:8]}_jordan_COMPLETE-VERIFIED")
    assert "SAMPLE" not in spouse.name + subscriber.name  # names stay inside the snapshot

    status = (subscriber / "SNAPSHOT_STATUS.txt").read_text()
    assert "Member(s):          JORDAN SAMPLE (Subscriber), member suffix 01, 1 claim(s) listed" in status
    assert "scope default: RILEY SAMPLE (Spouse), 2 claim(s) listed" in status
    m = json.loads((subscriber / "SNAPSHOT_MANIFEST.json").read_text())
    assert m["snapshot_format"] == 4 and m["members"][0]["member_name"] == "JORDAN SAMPLE"
    assert {a["scope"] for a in m["archive_members"]} == {"default", "jordan"}
    assert verify_snapshot(subscriber) == []
    assert snapshot_info(spouse)["members"] == "RILEY SAMPLE (Spouse)"

    (archive_root / "config.toml").write_text(f'snapshot_dir = "{snaps}"\n')
    assert cli.main(["--archive", str(archive_root), "verify-snapshot", "--all"]) == 0
    out = capsys.readouterr().out
    assert "SCOPE" in out and "MEMBER" in out and "jordan" in out and "JORDAN SAMPLE (Subscriber)" in out


def test_older_snapshot_members_read_from_bundled_database(tmp_path):
    snap = tmp_path / "old"
    shutil.copytree(FIXTURE / "snapshot", snap)
    info = snapshot_info(snap)
    assert info["snapshot_format"] == 2 and info["scope"] == "default"
    assert info["members"] == "JORDAN SAMPLE (Subscriber)"
    assert verify_snapshot(snap) == []
