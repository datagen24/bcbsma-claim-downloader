"""Runtime configuration.

Precedence: CLI flags > environment (``BCBSMA_ARCHIVE``) > ``<archive>/config.toml`` > defaults.
"""

import os
import sys
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

PORTAL_START_URL = "https://member.bluecrossma.com/myclaims"
API_BASE = "https://digitalapi.bluecrossma.com/digital/user-claims/v1"
# Observed 2026-11-12 as the SHP page's own document request.
EOB_DOCUMENT_URL = "https://digitalapi.bluecrossma.com/digital/user-claims/v3/eob-document"
# Observed 2026-12-06 as the Authorizations & Referrals page's only request.
AUTHORIZATIONS_URL = "https://digitalapi.bluecrossma.com/digital/user-claims/v3/my-authorizations-and-referrals"
# Read from the same page's code (2026-12-06): the medical decision letter, addressed by ?medhokID-rxCaseNum=.
AUTHORIZATION_LETTER_URL = "https://digitalapi.bluecrossma.com/digital/user-claims/v1/my-authorization-document"
# Observed 2026-12-14: a medication's View Progress lists its letters here (query priorAuthNumber, member-suffix).
PHARMACY_DOCUMENTS_URL = "https://digitalapi.bluecrossma.com/digital/user-claims/v1/my-prior-auth-rx-docs"


def default_archive_root() -> Path:
    # Deliberately outside Dropbox/iCloud: a sync client copying a live SQLite
    # WAL database is a corruption risk, and sync is not evidence of anything.
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "bcbsma-archive"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "bcbsma-archive"


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    backoff_base_seconds: float = 2.0
    backoff_max_seconds: float = 60.0
    max_retry_after_seconds: float = 300.0
    consecutive_forbidden_limit: int = 2
    # Consecutive claims ending in any failure (redirects, HTML login pages, errors) before the run stops,
    # since an expired session may not surface as HTTP 401.
    consecutive_failure_limit: int = 5


@dataclass(frozen=True)
class Settings:
    archive_root: Path = field(default_factory=default_archive_root)
    scope: str = "default"
    request_interval_seconds: float = 1.5
    request_jitter_seconds: float = 0.5
    login_timeout_seconds: float = 900.0
    # Reuse a saved, authenticated portal session (macOS Keychain; see docs/authentication.md) until the portal
    # rejects it. False restores a fresh, non-persistent browser context and interactive login on every run.
    session_reuse: bool = True
    # How long a saved session may take to produce the portal's own claims index before it counts as rejected.
    session_reuse_timeout_seconds: float = 60.0
    browser: str = "chromium"
    transport: str = "request"  # "request" (APIRequestContext) or "page" (in-page fetch)
    portal_start_url: str = PORTAL_START_URL
    api_base: str = API_BASE
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # Folder (e.g. inside the Dropbox case folder) that receives a closed,
    # read-only point-in-time snapshot after each capture. None disables it.
    snapshot_dir: Path | None = None
    # Cap for the opt-in predecessor probe. The probe itself can only be enabled on the command line.
    probe_max_requests: int = 25
    # Opt-in recheck (--recheck-absent): retrievals by number of claims absent from a complete index.
    recheck_max_requests: int = 25
    # A claim whose last recheck got a definitive 404/403 is not requested again for this long (no retry storms).
    recheck_backoff_hours: float = 168.0
    # Opt-in --recheck-lookups: claims earlier recovered by lookup, requested by number again (least recently
    # observed first). A 404/403 on such a recheck backs the claim off for recheck_backoff_hours.
    lookup_recheck_max_requests: int = 100
    # An index missing more than this fraction of the claims a previous index listed is treated as not comparable
    # with it (a different view or a partial response), so no claim is reported absent on its strength.
    visibility_mass_absence_fraction: float = 0.5
    # Opt-in document acquisition (--documents): only claim numbers the my-eobs listing names are requested.
    eob_document_url: str = EOB_DOCUMENT_URL
    document_max_requests: int = 50
    # A claim whose document was stored less than this long ago is not requested again in a later run.
    document_refetch_days: float = 7.0
    # Authorizations & Referrals: the listing is requested once in every capture (not --lookups-only) unless this is
    # false or --no-authorizations is given. Every medical decision letter the page offers is requested in every such
    # capture, with or without --documents (document_max_requests cap; no refetch window). Identical bytes are recorded
    # as a retrieval but not stored again.
    capture_authorizations: bool = True
    authorizations_url: str = AUTHORIZATIONS_URL
    authorization_letter_url: str = AUTHORIZATION_LETTER_URL
    pharmacy_documents_url: str = PHARMACY_DOCUMENTS_URL
    # Retention risk (report retention). A candidate, not a documented BCBSMA rule: see retention.py.
    retention_basis: str = "first_date_of_service"  # or "unknown"
    retention_window_months: int = 24
    retention_warning_days: tuple[int, ...] = (90, 60, 30)
    portal_timezone: str = "America/New_York"

    @property
    def db_path(self) -> Path:
        return self.archive_root / "archive.sqlite3"


_SIMPLE = {f.name for f in fields(Settings)} - {"archive_root", "retry"}
_RETRY = {f.name for f in fields(RetryPolicy)}


def load_settings(archive_root: Path | None = None, overrides: dict[str, Any] | None = None) -> Settings:
    root = archive_root or (Path(os.environ["BCBSMA_ARCHIVE"]) if os.environ.get("BCBSMA_ARCHIVE") else None)
    root = (root or default_archive_root()).expanduser()
    settings = Settings(archive_root=root)
    cfg_file = root / "config.toml"
    if cfg_file.is_file():
        settings = apply_mapping(settings, tomllib.loads(cfg_file.read_text("utf-8")))
    if overrides:
        settings = apply_mapping(settings, {k: v for k, v in overrides.items() if v is not None})
    validate(settings)
    return settings


def apply_mapping(settings: Settings, data: dict[str, Any]) -> Settings:
    simple = {k: v for k, v in data.items() if k in _SIMPLE}
    if "retention_warning_days" in simple:
        simple["retention_warning_days"] = tuple(int(x) for x in simple["retention_warning_days"])
    if simple.get("snapshot_dir"):
        simple["snapshot_dir"] = Path(str(simple["snapshot_dir"])).expanduser()
    unknown = set(data) - _SIMPLE - {"retry"} - _RETRY
    if unknown:
        raise ValueError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    retry_data = dict(data.get("retry", {}))
    retry_data.update({k: v for k, v in data.items() if k in _RETRY})
    retry = replace(settings.retry, **retry_data) if retry_data else settings.retry
    return replace(settings, retry=retry, **simple)


def validate(settings: Settings) -> None:
    if settings.request_interval_seconds < 0.5:
        raise ValueError("request_interval_seconds below 0.5s is not permitted (conservative pacing)")
    if not isinstance(settings.session_reuse, bool):
        raise ValueError("session_reuse must be true or false")
    if not isinstance(settings.capture_authorizations, bool):
        raise ValueError("capture_authorizations must be true or false")
    if not settings.session_reuse_timeout_seconds > 0:
        raise ValueError("session_reuse_timeout_seconds must be positive")
    if settings.retry.max_attempts < 1 or settings.retry.max_attempts > 10:
        raise ValueError("retry.max_attempts must be between 1 and 10")
    if settings.browser not in {"chromium", "webkit", "firefox"}:
        raise ValueError("browser must be chromium, webkit or firefox")
    if settings.transport not in {"request", "page"}:
        raise ValueError("transport must be 'request' or 'page'")
    if settings.retention_basis not in ("first_date_of_service", "unknown"):
        raise ValueError("retention_basis must be 'first_date_of_service' or 'unknown'")
    if settings.retention_window_months < 1 or any(d < 0 for d in settings.retention_warning_days):
        raise ValueError("retention_window_months must be positive and retention_warning_days non-negative")
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(settings.portal_timezone)
    except Exception:
        raise ValueError(f"unknown portal_timezone {settings.portal_timezone!r}") from None
    if not 0 < settings.visibility_mass_absence_fraction <= 1:
        raise ValueError("visibility_mass_absence_fraction must be in (0, 1]")
    if settings.lookup_recheck_max_requests < 0:
        raise ValueError("lookup_recheck_max_requests must not be negative")
    if settings.recheck_max_requests < 0 or settings.recheck_backoff_hours < 0:
        raise ValueError("recheck_max_requests and recheck_backoff_hours must not be negative")
    if not settings.scope or any(c in settings.scope for c in "/\\\0"):
        raise ValueError("scope must be a non-empty label without path separators")
