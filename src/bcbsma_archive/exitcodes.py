"""Process exit statuses. Stable values: automation depends on them."""

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    USAGE = 2
    CAPTURE_INCOMPLETE = 10  # run finished but some claims failed or a limit applied
    CAPTURE_INTERRUPTED = 11  # session expired, rate limited, or operator abort
    AUTH_REQUIRED = 12  # interactive login needed but no GUI session / login not completed
    CAPTURE_FAILED = 13  # index missing or invalid; nothing to enumerate
    LOCKED = 14  # another process holds the archive lock
    INTEGRITY_FAILURE = 20  # verify found missing or modified evidence
    DOCTOR_FAILURE = 30
