"""Session reuse: SessionManager + Collector with FakePortal and an in-memory store (no browser, no Keychain)."""

import json

import pytest
import synthetic as syn
from fakes import (SECRET_COOKIE, SECRET_SESSION_ID, SECRET_STORAGE, SECRET_TOKEN, FakePortal, MemoryStore, Reply,
                   saved_state, with_session_tokens)

from bcbsma_archive.config import load_settings
from bcbsma_archive.exitcodes import ExitCode
from bcbsma_archive.portal import SessionRejected, SessionUnavailable
from bcbsma_archive.session import SessionManager, portal_host
from bcbsma_archive.sessionstore import SESSION_STORAGE_KEY

NEEDLES = [SECRET_COOKIE, SECRET_STORAGE, SECRET_SESSION_ID, SECRET_TOKEN, SECRET_TOKEN.split()[1]]


def portal_for(claims, **kw):
    entries = [syn.index_entry(c) for c in claims]
    return FakePortal(syn.dumps(syn.index_doc(entries)), {c: syn.dumps(syn.detail(c)) for c in claims}, **kw)


class Opener:
    """Scripted ``open_portal(state)``: each call takes the next outcome (a portal or an exception)."""

    def __init__(self, *outcomes) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict | None] = []
        self.interactive: list[bool] = []

    def __call__(self, state, interactive=False):
        self.calls.append(state)
        self.interactive.append(interactive)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def events(conn, run_id, *types):
    rows = conn.execute("SELECT event_type, detail FROM audit_events WHERE run_id = ? ORDER BY event_id",
                        (run_id,)).fetchall()
    return [(t, json.loads(d)) for t, d in rows if not types or t in types]


@pytest.fixture
def host(settings):
    return portal_host(settings)


def manager(settings, store, opener, notes=None):
    return SessionManager(settings, store, opener, progress=lambda m: None,
                          notify=(notes.append if notes is not None else None))


def test_first_run_logs_in_interactively_and_saves_the_session(make_collector, conn, settings, host):
    store, notes = MemoryStore(), []
    portal = portal_for(["A1"])
    opener = Opener(portal)
    res = make_collector(manager(settings, store, opener, notes).open).capture()
    assert res.status == "complete"
    assert opener.calls == [None]  # fresh context, interactive login
    assert notes == ["Scheduled claims capture is waiting for you to log in."]
    assert store.info(settings.scope, host) is not None and store.saves == 2  # after login and at close
    assert events(conn, res.run_id, "session_reused", "session_expired") == []


def test_saved_session_is_reused_without_login_or_notification(make_collector, conn, settings, host):
    store, notes = MemoryStore(), []
    store.put(settings.scope, host, saved_state(), saved_at="2026-11-20T12:00:00.000000+00:00")
    portal = portal_for(["A1", "B2"])
    opener = Opener(portal)
    res = make_collector(manager(settings, store, opener, notes).open).capture()
    assert res.status == "complete" and res.successful == 2
    assert opener.calls == [saved_state()]
    assert notes == []
    (ev, detail), = events(conn, res.run_id, "session_reused", "session_expired")
    assert ev == "session_reused" and detail["saved_at"] == "2026-11-20T12:00:00.000000+00:00"
    assert detail["cookies"] == 2 and "segment_id" in detail
    # session_established comes first, then the reuse event, in the same segment
    types = [t for t, _ in events(conn, res.run_id)]
    assert types.index("session_established") < types.index("session_reused")


@pytest.mark.parametrize("rejection", [SessionRejected("index_http_401", definitive=True),
                                       SessionRejected("index_http_403", definitive=True)])
def test_refused_session_drops_its_tokens_and_a_device_seeded_login_follows(make_collector, conn, settings, host,
                                                                             rejection):
    store, notes = MemoryStore(), []
    store.put(settings.scope, host, with_session_tokens(saved_state("stale-cookie-value-000000")))
    fresh = portal_for(["A1"])
    opener = Opener(rejection, fresh)
    res = make_collector(manager(settings, store, opener, notes).open).capture()
    assert res.status == "complete"
    assert opener.calls[0]["cookies"][0]["value"] == "stale-cookie-value-000000"
    # the login is seeded with the remembered device (cookies, localStorage), never the refused tokens
    assert opener.calls[1] == saved_state("stale-cookie-value-000000") and opener.interactive == [False, True]
    assert notes == ["Scheduled claims capture is waiting for you to log in."]  # only once login is needed
    (ev, detail), = events(conn, res.run_id, "session_reused", "session_expired")
    assert ev == "session_expired"
    assert detail == {"reason": rejection.reason, "saved_at": detail["saved_at"], "age_hours": detail["age_hours"],
                      "discarded": True, "interactive_login_required": True, "segment_id": detail["segment_id"],
                      "login_seeded_with_saved_state": True}
    # the stale state was replaced by the fresh login's state
    assert store.load(settings.scope, host)[0] == saved_state()


def test_reused_portal_whose_index_is_not_200_is_never_handed_to_the_collector(make_collector, conn, settings,
                                                                               host):
    """A stale cookie must not yield a capture that looks partial: the 401 index is not evidence of anything."""
    store = MemoryStore()
    store.put(settings.scope, host, saved_state())
    stale = portal_for(["A1", "B2"], observed_index_status=401)
    fresh = portal_for(["A1", "B2", "C3"])
    res = make_collector(manager(settings, store, Opener(stale, fresh)).open).capture()
    assert stale.closed and stale.requests == []
    assert res.status == "complete" and res.expected == 3 and res.successful == 3
    assert conn.execute("SELECT COUNT(*) FROM failed_responses").fetchone()[0] == 0
    (ev, detail), = events(conn, res.run_id, "session_expired")
    assert detail["reason"] == "index_http_401" and detail["discarded"] is True


def test_timeout_keeps_saved_state_but_still_falls_back(make_collector, conn, settings, host):
    store = MemoryStore()
    store.put(settings.scope, host, saved_state())
    fresh = portal_for(["A1"])
    fresh.state = None  # nothing new to save: the old state must survive untouched
    res = make_collector(manager(settings, store, Opener(SessionRejected("timeout", definitive=False),
                                                         fresh)).open).capture()
    assert res.status == "complete"
    (ev, detail), = events(conn, res.run_id, "session_expired")
    assert detail["reason"] == "timeout" and detail["discarded"] is False
    assert store.clears == 0 and store.info(settings.scope, host) is not None


def test_login_page_keeps_state_seeds_the_login_and_records_diagnostics(make_collector, conn, settings, host):
    """The live 2026-11-23 case: a login-looking page. Unverified as proof of expiry, so nothing is discarded; the
    interactive login runs in a browser seeded with the saved cookies (remembered device), and the event says where
    the browser went (host and path only)."""
    store = MemoryStore()
    store.put(settings.scope, host, saved_state())
    diag = {"trail": ["member.bluecrossma.com/myclaims", "member.bluecrossma.com/login"], "matched": "path",
            "elapsed_seconds": 10.4, "index_seen": False}
    fresh = portal_for(["A1"])
    opener = Opener(SessionRejected("login_page", definitive=False, detail=diag), fresh)
    res = make_collector(manager(settings, store, opener).open).capture()
    assert res.status == "complete"
    assert opener.calls == [saved_state(), saved_state()] and opener.interactive == [False, True]
    (ev, detail), = events(conn, res.run_id, "session_expired")
    assert detail["reason"] == "login_page" and detail["discarded"] is False
    assert detail["login_seeded_with_saved_state"] is True
    assert {k: detail[k] for k in diag} == diag
    assert store.clears == 0
    for needle in NEEDLES:
        assert needle not in json.dumps(detail)


def test_expired_event_is_recorded_when_the_fallback_login_also_fails(make_collector, conn, settings, host):
    """The main scheduled case: the cookie died and nobody completed the login."""
    store, notes = MemoryStore(), []
    store.put(settings.scope, host, saved_state())
    store.put(settings.scope, host, with_session_tokens(saved_state()))
    opener = Opener(SessionRejected("index_http_403", definitive=True), SessionUnavailable("login timed out"))
    res = make_collector(manager(settings, store, opener, notes).open).capture()
    assert res.status == "interrupted" and res.exit_code == ExitCode.AUTH_REQUIRED
    # nobody logged in: the refused tokens are gone, the remembered device is kept for the next run
    assert notes and store.load(settings.scope, host)[0] == saved_state()
    (ev, detail), = events(conn, res.run_id, "session_expired")
    assert detail["reason"] == "index_http_403" and detail["interactive_login_required"] is True


def test_401_mid_run_discards_the_saved_tokens_and_does_not_resave(make_collector, conn, settings, host):
    store = MemoryStore()
    store.put(settings.scope, host, with_session_tokens(saved_state()))
    portal = portal_for(["A1", "B2"])
    portal.state = with_session_tokens(saved_state())
    portal.script("B2", Reply(status=401))
    res = make_collector(manager(settings, store, Opener(portal)).open).capture()
    assert res.status == "interrupted" and res.exit_code == ExitCode.CAPTURE_INTERRUPTED
    assert store.load(settings.scope, host)[0] == saved_state()  # tokens dropped, remembered device kept
    # saved after reuse, then once as the device-only state; nothing written back at close
    assert portal.closed and store.saves == 2


@pytest.mark.parametrize("reply,discarded", [
    (Reply(status=302, headers={"location": "https://login.example.test/signin"}), True),
    (Reply(status=302, headers={"location": "/digital/user-claims/v1/login?next=x"}), True),
    (Reply(status=304, headers={}), False),
    (Reply(status=307, headers={"location": "https://digitalapi.bluecrossma.com/digital/user-claims/v1/x"}), False),
])
def test_mid_run_redirect_rule(make_collector, settings, host, reply, discarded):
    store = MemoryStore()
    store.put(settings.scope, host, with_session_tokens(saved_state()))
    portal = portal_for(["A1", "B2"])
    portal.state = with_session_tokens(saved_state())
    portal.script("A1", reply, Reply(status=500), Reply(status=500), Reply(status=500))
    make_collector(manager(settings, store, Opener(portal)).open).capture()
    assert (SESSION_STORAGE_KEY not in store.load(settings.scope, host)[0]) is discarded


def test_reuse_disabled_never_touches_the_store(make_collector, settings, archive_root, host):
    s = load_settings(archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0,
                                     "session_reuse": False})
    store = MemoryStore()
    store.put(s.scope, host, saved_state())
    opener = Opener(portal_for(["A1"]))
    res = make_collector(manager(s, store, opener).open, s).capture()
    assert res.status == "complete" and opener.calls == [None]
    assert (store.loads, store.saves, store.clears) == (0, 0, 0)


def test_sessions_are_kept_per_scope(make_collector, archive_root, host):
    store = MemoryStore()
    store.put("partner", host, saved_state())
    s = load_settings(archive_root, {"request_interval_seconds": 1.0, "request_jitter_seconds": 0.0})
    opener = Opener(portal_for(["A1"]))
    make_collector(manager(s, store, opener).open, s).capture()
    assert opener.calls == [None]  # scope 'default' must not borrow the 'partner' login


def test_save_failure_does_not_break_the_capture(make_collector, settings, capsys):
    msgs = []
    m = SessionManager(settings, MemoryStore(fail_save=True), Opener(portal_for(["A1"])), progress=msgs.append)
    res = make_collector(m.open).capture()
    assert res.status == "complete"
    assert any("could not be saved for reuse" in x for x in msgs)


def test_no_saved_session_value_reaches_archive_or_output(make_collector, conn, settings, host, capsys, tmp_path,
                                                          monkeypatch):
    """Cookie and localStorage values of the saved session, echoed by the portal, are scrubbed everywhere."""
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    store = MemoryStore()
    store.put(settings.scope, host, saved_state())
    portal = portal_for(["A1", "B2", "C3"])
    portal.script("B2", Reply(error=f"Error: request failed\n  - cookie: PORTALSESSION={SECRET_COOKIE}\n"
                                    f"  storage {SECRET_STORAGE}"))
    portal.script("C3", Reply(status=500, body=f'{{"echo":"{SECRET_COOKIE}","t":"{SECRET_STORAGE}"}}'.encode()),
                  Reply(status=500, body=f'{{"echo":"{SECRET_COOKIE}"}}'.encode()),
                  Reply(status=500, body=b"{}"), Reply(status=500, body=b"{}"))
    msgs = []
    m = SessionManager(settings, store, Opener(portal), progress=msgs.append)
    res = make_collector(m.open).capture()
    assert res.status != "complete"
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    dump = "\n".join(conn.iterdump())
    for n in NEEDLES:
        assert n not in dump
    for path in settings.archive_root.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            for n in NEEDLES:
                assert n.encode() not in data, f"secret found in {path.name}"
    from bcbsma_archive.archive import ArchiveFS
    from bcbsma_archive.snapshot import write_snapshot

    snap = write_snapshot(conn, ArchiveFS(settings.archive_root), tmp_path / "snapshots", res.run_id)
    files = [p for p in snap.rglob("*") if p.is_file()]
    assert files
    for path in files:
        data = path.read_bytes()
        for n in NEEDLES:
            assert n.encode() not in data, f"secret found in snapshot file {path.name}"
    monkeypatch.setattr(sessionstore, "default_store", lambda: store)
    assert cli.main(["--archive", str(settings.archive_root), "session", "status"]) == 0
    assert cli.main(["--archive", str(settings.archive_root), "session", "status", "--json"]) == 0
    out = capsys.readouterr()
    for n in NEEDLES:
        assert n not in out.out + out.err + "\n".join(msgs) + str(res)


def test_session_status_and_clear_commands(settings, host, monkeypatch, capsys):
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    store = MemoryStore()
    monkeypatch.setattr(sessionstore, "default_store", lambda: store)
    root = str(settings.archive_root)
    assert cli.main(["--archive", root, "session", "status"]) == 0
    assert "saved session: none" in capsys.readouterr().out
    store.put("default", host, saved_state(), saved_at="2026-11-20T12:00:00.000000+00:00")
    assert cli.main(["--archive", root, "session", "status", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["saved"]["saved_at"] == "2026-11-20T12:00:00.000000+00:00" and doc["saved"]["cookies"] == 2
    assert doc["portal_host"] == "member.bluecrossma.com" and doc["session_reuse"] is True
    assert cli.main(["--archive", root, "session", "status", "--scope", "partner"]) == 0
    assert "saved session: none" in capsys.readouterr().out
    assert cli.main(["--archive", root, "session", "clear"]) == 0
    assert "removed" in capsys.readouterr().out and store.info("default", host) is None
    assert cli.main(["--archive", root, "session", "clear"]) == 0
    assert "nothing to remove" in capsys.readouterr().out
    # status and clear never create or open the archive database
    assert not settings.db_path.exists()


def test_session_command_without_keychain(settings, capsys):
    from bcbsma_archive import cli

    assert cli.main(["--archive", str(settings.archive_root), "session", "status"]) == ExitCode.ERROR
    assert "Keychain" in capsys.readouterr().err


def test_capture_cli_uses_the_session_manager(archive_root, monkeypatch, capsys):
    """cmd_capture wiring: saved session reused, no notification even in scheduled mode."""
    import bcbsma_archive.browser as browser
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    store = MemoryStore()
    store.put("default", "member.bluecrossma.com", saved_state())
    portal = portal_for(["A1"])
    seen, notes = [], []
    monkeypatch.setenv("BCBSMA_SCHEDULED", "1")
    monkeypatch.setattr(sessionstore, "default_store", lambda: store)
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    monkeypatch.setattr(browser, "notify_operator", notes.append)
    monkeypatch.setattr(browser, "open_portal",
                        lambda settings, progress=None, storage_state=None, interactive=False:
                            seen.append(storage_state) or portal)
    code = cli.main(["--archive", str(archive_root), "capture", "--interval", "1", "--no-snapshot"])
    assert code == 0 and seen == [saved_state()] and notes == []
    err = capsys.readouterr().err
    assert "Saved session accepted" in err and "  login:      saved session reused (saved " in err
    conn = __import__("bcbsma_archive.db", fromlist=["connect"]).connect(archive_root / "archive.sqlite3")
    try:
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type = 'session_reused'").fetchone()[0] == 1
    finally:
        conn.close()


def test_discover_documents_reuses_the_saved_session(archive_root, monkeypatch, capsys):
    """discover-documents logs in through the same saved-session path as capture: no login, no MFA."""
    import bcbsma_archive.browser as browser
    import bcbsma_archive.discovery as discovery
    import bcbsma_archive.sessionstore as sessionstore
    from bcbsma_archive import cli

    s = load_settings(archive_root, {})
    store = MemoryStore()
    store.put(s.scope, portal_host(s), saved_state())
    portal = portal_for(["A1"])
    calls = []

    def fake_open_portal(settings, progress=None, storage_state=None, interactive=False):
        calls.append((storage_state, interactive))
        return portal

    def fake_run(p, root, minutes, progress=print, **kw):
        assert getattr(p, "_portal", None) is portal  # the managed (saved-session) portal reaches the recorder
        folder = root / "discovery" / "x"
        folder.mkdir(parents=True)
        (folder / "network-log.json").write_text(json.dumps({"entries": [], "end_reason": "test"}))
        return folder

    monkeypatch.setattr(sessionstore, "default_store", lambda: store)
    monkeypatch.setattr(browser, "gui_session_available", lambda: True)
    monkeypatch.setattr(browser, "open_portal", fake_open_portal)
    monkeypatch.setattr(discovery, "run_discovery", fake_run)
    assert cli.main(["--archive", str(archive_root), "discover-documents", "--minutes", "1"]) == 0
    assert calls == [(saved_state(), False)]  # the saved state, not a fresh interactive login
    assert "Login: saved session reused" in capsys.readouterr().err
    assert store.saves >= 1  # the session is saved back for the next run
