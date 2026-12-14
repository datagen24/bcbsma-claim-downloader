"""BCBSMA claims evidence archive."""

from importlib import metadata

try:
    __version__ = metadata.version("bcbsma-claims-archive")
except metadata.PackageNotFoundError:  # pragma: no cover - running from source
    __version__ = "0.0.0+source"

COLLECTOR_NAME = "bcbsma-claims-archive"


def collector_version() -> str:
    return f"{COLLECTOR_NAME}/{__version__}"
