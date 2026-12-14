"""UTC timestamp helpers. All stored timestamps are ISO-8601 with an explicit offset."""

from datetime import UTC, datetime


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime refused; timestamps must be timezone-aware")
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def now_iso() -> str:
    return iso(utc_now())


def compact(dt: datetime) -> str:
    """Filesystem-safe UTC stamp, e.g. 20261110T180102Z."""
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
