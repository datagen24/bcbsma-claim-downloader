"""Operator-supplied claim numbers (schema 9): numbers taken from paper EOBs or provider records, requested by number.

Numbers come from the command line or from a file with one claim number per line. Anything after the number on a
line (separated by whitespace) is kept as that number's source note; ``#`` starts a comment. The numbers are PHI:
they are written only to the archive database, never to progress output.
"""

import re
from pathlib import Path

LOOKUP_MAX_REQUESTS = 25
DEFAULT_SOURCE = "operator-supplied"
_CLAIM = re.compile(r"[A-Za-z0-9]{6,24}")


class LookupInputError(ValueError):
    pass


def _check(claim: str, where: str) -> str:
    if not _CLAIM.fullmatch(claim):
        raise LookupInputError(f"{where}: not a claim number (6-24 letters or digits)")
    return claim


def parse_lookups(cli_claims: list[str] | None, file: Path | None, source: str | None) -> list[tuple[str, str]]:
    """(claim_number, source) pairs in input order, duplicates dropped. Raises LookupInputError."""
    default = (source or "").strip() or DEFAULT_SOURCE
    out: dict[str, str] = {}
    for n, claim in enumerate(cli_claims or [], 1):
        out.setdefault(_check(claim.strip(), f"--lookup value {n}"), default)
    if file is not None:
        try:
            text = Path(file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise LookupInputError(f"cannot read lookup file: {exc.strerror or exc}") from None
        for n, line in enumerate(text.splitlines(), 1):
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            claim, *rest = re.split(r"\s+", line, maxsplit=1)
            note = rest[0].strip() if rest else ""
            out.setdefault(_check(claim.strip(), f"lookup file line {n}"),
                           f"{default}; {note}" if note else default)
    if len(out) > LOOKUP_MAX_REQUESTS:
        raise LookupInputError(f"{len(out)} claim numbers given; at most {LOOKUP_MAX_REQUESTS} per run")
    return list(out.items())
