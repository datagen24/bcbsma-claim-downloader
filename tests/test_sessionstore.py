"""KeychainStore: chunking, atomic generations, digest checks, and no secret on argv or in errors.

Most tests drive a simulated ``security`` binary. One test uses a real, throwaway keychain file in tmp_path
(macOS only); no test touches the login keychain.
"""

import base64
import os
import shlex
import shutil
import subprocess
import sys

import pytest
from fakes import SECRET_COOKIE, SECRET_STORAGE, saved_state

from bcbsma_archive.sessionstore import CHUNK_CHARS, SERVICE, KeychainStore, SessionStoreError, encode_state

HOST = "member.bluecrossma.com"


def big_state(n: int = 60) -> dict:
    state = saved_state()
    # incompressible values force several chunks
    state["cookies"] += [{"name": f"c{i}", "value": base64.b64encode(os.urandom(120)).decode(),
                          "domain": HOST, "path": "/", "expires": 1893456000 + i, "httpOnly": False,
                          "secure": True, "sameSite": "Lax"} for i in range(n)]
    return state


class FakeSecurity:
    """Enough of /usr/bin/security for KeychainStore, recording every argv and stdin."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}
        self.argvs: list[list[str]] = []
        self.stdins: list[str] = []
        self.fail_writes = False

    def __call__(self, argv, input=None, **kw):
        self.argvs.append(list(argv))
        cmd = argv[1]
        if cmd == "-i":
            self.stdins.append(input)
            if self.fail_writes:
                # the real tool echoes the offending input line on stderr
                return subprocess.CompletedProcess(argv, 1, "", f"security: unknown command {input[:200]!r}")
            for line in input.splitlines():
                words = shlex.split(line)
                assert words[0] == "add-generic-password" and len(line) < 3500
                args = dict(zip(words[2::2], words[3::2]))
                self.items[(args["-s"], args["-a"])] = args["-w"]
            return subprocess.CompletedProcess(argv, 0, "", "")
        args = dict(zip(argv[2::2], argv[3::2]))
        key = (args["-s"], args["-a"])
        if cmd == "find-generic-password":
            if key not in self.items:
                return subprocess.CompletedProcess(argv, 44, "", "not found")
            return subprocess.CompletedProcess(argv, 0, self.items[key] + "\n", "")
        if cmd == "delete-generic-password":
            return subprocess.CompletedProcess(argv, 0 if self.items.pop(key, None) is not None else 44, "", "")
        raise AssertionError(cmd)


@pytest.fixture
def sec():
    return FakeSecurity()


def test_round_trip_in_several_chunks_with_no_secret_on_argv(sec):
    store = KeychainStore(runner=sec)
    state = big_state()
    assert len(encode_state(state)) > 2 * CHUNK_CHARS
    info = store.save("default", HOST, state)
    assert info.cookies == len(state["cookies"]) and info.origins == 1
    assert info.earliest_cookie_expiry == "2030-01-01T00:00:00.000000+00:00"
    loaded, info2 = store.load("default", HOST)
    assert loaded == state and info2 == info
    assert store.info("default", HOST) == info
    chunk_items = [a for (s, a) in sec.items if s == SERVICE and not a.endswith(".m")]
    assert len(chunk_items) >= 3
    blob = encode_state(state)
    for argv in sec.argvs:
        joined = " ".join(argv)
        assert SECRET_COOKIE not in joined and blob[:CHUNK_CHARS] not in joined
        for part in (blob[i:i + 100] for i in range(0, len(blob), 100)):
            assert part not in joined
    # names carry no scope or host text
    assert all("default" not in a and "bluecross" not in a for (_s, a) in sec.items)


def test_resave_replaces_the_previous_generation(sec):
    store = KeychainStore(runner=sec)
    store.save("default", HOST, big_state())
    first = set(sec.items)
    store.save("default", HOST, saved_state("second-cookie-value-0000"))
    assert store.load("default", HOST)[0] == saved_state("second-cookie-value-0000")
    leftovers = {a for (_s, a) in first if not a.endswith(".m")} & {a for (_s, a) in sec.items}
    assert leftovers == set()


def test_scopes_are_separate(sec):
    store = KeychainStore(runner=sec)
    store.save("default", HOST, saved_state())
    assert store.load("partner", HOST) is None and store.info("partner", HOST) is None
    assert store.load("default", "other.example") is None


def test_missing_chunk_or_tampering_means_no_session_and_is_cleared(sec):
    store = KeychainStore(runner=sec)
    store.save("default", HOST, big_state())
    chunk = next(k for k in sec.items if k[1].endswith(".1"))
    sec.items[chunk] = sec.items[chunk][::-1]
    assert store.load("default", HOST) is None
    assert sec.items == {}
    store.save("default", HOST, big_state())
    del sec.items[next(k for k in sec.items if k[1].endswith(".0"))]
    assert store.load("default", HOST) is None and sec.items == {}


def test_clear(sec):
    store = KeychainStore(runner=sec)
    assert store.clear("default", HOST) is False
    store.save("default", HOST, big_state())
    assert store.clear("default", HOST) is True and sec.items == {}


def test_write_failure_never_echoes_security_output(sec):
    store = KeychainStore(runner=sec)
    sec.fail_writes = True
    with pytest.raises(SessionStoreError) as exc:
        store.save("default", HOST, saved_state())
    msg = str(exc.value)
    assert msg == "Keychain write failed (security exit 1)"
    assert SECRET_COOKIE not in msg and SECRET_STORAGE not in msg
    assert sec.items == {}


def test_read_failure_raises_without_output(sec):
    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 51, f"{SECRET_COOKIE}", f"{SECRET_STORAGE}")

    with pytest.raises(SessionStoreError) as exc:
        KeychainStore(runner=broken).info("default", HOST)
    assert str(exc.value) == "Keychain read failed (security exit 51)"


def test_keychain_path_with_quote_is_refused():
    with pytest.raises(ValueError):
        KeychainStore('/tmp/a"b.keychain-db')


@pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("security"), reason="macOS security tool")
def test_real_security_tool_with_a_throwaway_keychain(tmp_path):
    kc = str(tmp_path / "bcbsma-test.keychain-db")
    before = subprocess.run(["security", "list-keychains", "-d", "user"], capture_output=True, text=True).stdout
    subprocess.run(["security", "create-keychain", "-p", "test-only", kc], check=True, capture_output=True)
    try:
        subprocess.run(["security", "unlock-keychain", "-p", "test-only", kc], check=True, capture_output=True)
        store = KeychainStore(kc)
        state = big_state(80)
        store.save("default", HOST, state)
        store.save("default", HOST, state)  # second generation replaces the first
        assert store.load("default", HOST)[0] == state
        assert store.info("default", HOST).cookies == len(state["cookies"])
        assert store.clear("default", HOST) is True
        assert store.load("default", HOST) is None
        dump = subprocess.run(["security", "dump-keychain", kc], capture_output=True, text=True).stdout
        assert SERVICE not in dump  # every item removed
    finally:
        subprocess.run(["security", "delete-keychain", kc], capture_output=True)
        after = subprocess.run(["security", "list-keychains", "-d", "user"], capture_output=True, text=True).stdout
        assert after == before  # the user's keychain search list is untouched


def test_failed_resave_leaves_no_session_material_behind(sec):
    store = KeychainStore(runner=sec)
    store.save("default", HOST, big_state())
    sec.fail_writes = True
    with pytest.raises(SessionStoreError):
        store.save("default", HOST, saved_state("second-cookie-value-0000"))
    assert sec.items == {}  # neither the half-written new one nor the old one lingers
    assert store.info("default", HOST) is None


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["security"], 30), FileNotFoundError("security")])
def test_hung_or_missing_security_is_a_store_error(error):
    def runner(argv, **kw):
        raise error

    store = KeychainStore(runner=runner)
    for call in (lambda: store.info("default", HOST), lambda: store.load("default", HOST),
                 lambda: store.save("default", HOST, saved_state()), lambda: store.clear("default", HOST)):
        with pytest.raises(SessionStoreError) as exc:
            call()
        assert SECRET_COOKIE not in str(exc.value)


def test_scrub_values_skip_ordinary_local_storage_settings():
    from bcbsma_archive.sessionstore import state_secret_values

    state = saved_state()
    state["origins"][0]["localStorage"] += [{"name": "locale", "value": "en-US-long"},
                                            {"name": "lastPage", "value": "https://member.bluecrossma.com/myclaims"},
                                            {"name": "theme", "value": "high contrast mode enabled"},
                                            {"name": "x", "value": "Zm9vYmFyYmF6cXV4cXV1eHF1dXhxdXV4"},
                                            {"name": "userId", "value": "member-0001"}]
    values = state_secret_values(state)
    assert SECRET_COOKIE in values and SECRET_STORAGE in values
    assert "Zm9vYmFyYmF6cXV4cXV1eHF1dXhxdXV4" in values and "member-0001" in values
    assert not {"en-US-long", "https://member.bluecrossma.com/myclaims", "high contrast mode enabled"} & set(values)
