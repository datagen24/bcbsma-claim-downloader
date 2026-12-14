"""Environment and archive health checks."""

import importlib.metadata
import os
import sqlite3
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .archive import ArchiveFS
from .config import Settings
from .migrations import LATEST_VERSION, current_version


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str


def _synced_path(path: Path) -> bool:
    p = str(path.expanduser().resolve())
    home = str(Path.home())
    markers = (f"{home}/Library/CloudStorage", f"{home}/Library/Mobile Documents", f"{home}/Dropbox")
    return p.startswith(markers)


def run_checks(settings: Settings, check_browser: bool = True) -> list[Check]:
    checks: list[Check] = []
    v = sys.version_info
    checks.append(Check("python", "ok" if v >= (3, 12) else "fail", f"{v.major}.{v.minor}.{v.micro}"))

    try:
        pw_version = importlib.metadata.version("playwright")
        checks.append(Check("playwright package", "ok", pw_version))
    except importlib.metadata.PackageNotFoundError:
        checks.append(Check("playwright package", "fail", "not installed (uv sync)"))
        check_browser = False

    if check_browser:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as pw:
                exe = Path(getattr(pw, settings.browser).executable_path)
            checks.append(Check(f"{settings.browser} browser", "ok" if exe.exists() else "fail",
                                str(exe) if exe.exists() else f"missing; run: uv run playwright install {settings.browser}"))
        except Exception as exc:
            checks.append(Check(f"{settings.browser} browser", "fail", f"{type(exc).__name__}"))

    root = settings.archive_root
    if root.exists():
        mode = stat.S_IMODE(root.stat().st_mode)
        writable = os.access(root, os.W_OK)
        perm_ok = mode & 0o077 == 0
        checks.append(Check("archive directory", "ok" if writable and perm_ok else ("fail" if not writable else "warn"),
                            f"{root} mode {oct(mode)}" + ("" if perm_ok else " (group/other access; expected 0700)")))
    else:
        checks.append(Check("archive directory", "warn", f"{root} does not exist yet (created on first capture)"))
    if _synced_path(root):
        checks.append(Check("archive location", "warn",
                            "archive root is inside a cloud-synced folder; keep the live database local and use"
                            " snapshot_dir for synced copies"))
    if settings.snapshot_dir is not None:
        sd = settings.snapshot_dir
        ok = sd.exists() and os.access(sd, os.W_OK) or (not sd.exists() and os.access(sd.parent, os.W_OK))
        checks.append(Check("snapshot directory", "ok" if ok else "fail", str(sd)))
    else:
        checks.append(Check("snapshot directory", "warn", "not configured; no point-in-time copies are published"))

    checks.append(Check("sqlite", "ok", sqlite3.sqlite_version))
    if settings.db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{settings.db_path}?mode=ro", uri=True)
            ver = current_version(conn)
            integ = conn.execute("PRAGMA quick_check").fetchone()[0]
            conn.close()
            checks.append(Check("schema version", "ok" if ver == LATEST_VERSION else ("fail" if ver > LATEST_VERSION
                                else "warn"), f"{ver} (code supports {LATEST_VERSION})"))
            checks.append(Check("sqlite quick_check", "ok" if integ == "ok" else "fail", integ))
        except sqlite3.Error as exc:
            checks.append(Check("sqlite connectivity", "fail", type(exc).__name__))
    else:
        checks.append(Check("database", "warn", "no database yet"))

    if settings.db_path.exists():
        from .db import connect
        from .verify import verify_all

        conn = connect(settings.db_path, apply_migrations=False)
        try:
            if current_version(conn) == LATEST_VERSION:
                report = verify_all(conn, ArchiveFS(root))
                checks.append(Check("filesystem/database consistency", "ok" if report.ok else "fail",
                                    f"{report.responses_checked} responses, {len(report.errors)} error(s),"
                                    f" {len(report.problems) - len(report.errors)} warning(s)"))
        finally:
            conn.close()

    if sys.platform == "darwin":
        try:
            out = subprocess.run(["fdesetup", "status"], capture_output=True, text=True, timeout=5).stdout.strip()
            checks.append(Check("FileVault", "ok" if "On" in out else "warn", out or "unknown"))
        except (OSError, subprocess.SubprocessError):
            checks.append(Check("FileVault", "warn", "could not determine"))
    return checks
