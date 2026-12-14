# Installation and configuration

## Platform support

**This release has only been tested on macOS (Apple Silicon).** Several features rely on macOS itself:

| Feature | On macOS | Elsewhere (untested) |
|---|---|---|
| Saved logins ([session reuse](authentication.md#saved-sessions)) | Held in the macOS Keychain through `/usr/bin/security` | Not available. Every capture needs a full login with MFA, and `bcbsma session …` exits with an error. |
| Default archive location | `~/Library/Application Support/bcbsma-archive/` | `$XDG_DATA_HOME/bcbsma-archive/`, or `~/.local/share/bcbsma-archive/` |
| Scheduled captures ([scheduling](scheduling.md)) | launchd LaunchAgents (examples in `examples/launchd/`) | No scheduler support or examples |
| "Waiting for you to log in" notification | macOS notification via `osascript` | None |
| Detecting a desktop session for the browser | `launchctl managername` reports `Aqua` | `DISPLAY` or `WAYLAND_DISPLAY` is set |
| Keeping snapshot work folders out of Dropbox sync | `com.dropbox.ignored` extended attribute | Not set |
| `bcbsma doctor` disk-encryption check | Reports FileVault status | Skipped |

The code has fallbacks for Linux, but nobody has run them. Windows is not supported: the archive lock uses POSIX
file locking (`fcntl`). Reports from Linux users are welcome.

## Requirements

- macOS on Apple Silicon (see above)
- [uv](https://docs.astral.sh/uv/) (for example `brew install uv`)
- Python 3.12 or later (uv can install it for you)
- A Blue Cross Blue Shield of Massachusetts MyBlue member login with MFA set up. You log in yourself; the tool never
  sees or stores your password.

## Install

Clone the repository, then from its folder:

```bash
uv sync                                   # create .venv and install dependencies
uv run playwright install chromium        # the browser build that matches the installed Playwright
uv run bcbsma doctor                      # check the setup
```

If you keep the checkout inside Dropbox, keep the virtual environment out of sync first:

```bash
xattr -w com.dropbox.ignored 1 .venv
```

`bcbsma doctor` exits 0 when every check passes and 30 when one fails. Warnings such as "no database yet" are normal
before the first capture.

## Where data is stored

Everything the tool captures lives in one **archive root**: a SQLite database (`archive.sqlite3`), the raw response
files, backups and the optional `config.toml`. It is chosen in this order:

1. `--archive PATH` on the command line (before the command: `bcbsma --archive PATH capture`)
2. the `BCBSMA_ARCHIVE` environment variable
3. the platform default (see the table above)

Keep the archive root on a **local disk**, not inside Dropbox, iCloud Drive or another synced folder. A sync client
copying a live SQLite database can corrupt it; `bcbsma doctor` warns if the archive root is in one. To keep copies
in a synced or shared folder, set `snapshot_dir` (below): after each capture the tool writes a closed, read-only,
verifiable snapshot there.

The archive holds protected health information. See [security.md](security.md).

## Settings

Settings are applied in this order, each overriding the one before:

1. built-in defaults
2. `config.toml` in the archive root
3. command-line flags

No configuration file is needed to start: the defaults work. Create `config.toml` in the archive root when you want
to change something. An unknown key or an invalid value stops every command with exit status 2 and names the
problem, so a typo is never silently ignored.

### A typical config.toml

```toml
# Publish a read-only, point-in-time snapshot here after every capture.
snapshot_dir = "~/Library/CloudStorage/Dropbox/Records/BCBSMA-Claims-Snapshots"

# Seconds between requests to the portal, plus up to this much random extra.
request_interval_seconds = 1.5
request_jitter_seconds = 0.5

# Reuse the Keychain-held login until the portal rejects it (macOS only).
session_reuse = true

[retry]
consecutive_failure_limit = 5   # stop after this many claims in a row fail (usually an expired session)
```

### All settings

Paths may start with `~`.

**Capture and pacing**

| Key | Default | Meaning |
|---|---|---|
| `scope` | `"default"` | Label for the MyBlue login a capture covers. Use one scope per login; see [Several people](#several-people). No `/` or `\`. |
| `request_interval_seconds` | `1.5` | Pause between portal requests. Values below `0.5` are refused. |
| `request_jitter_seconds` | `0.5` | Random extra pause added to each interval. |
| `transport` | `"request"` | How claim details are requested: `"request"` (Playwright's request client, sharing the browser's cookies) or `"page"` (`fetch()` inside the portal page). Try `"page"` if the portal rejects `"request"`. |
| `browser` | `"chromium"` | `"chromium"`, `"webkit"` or `"firefox"`. Install the matching build with `uv run playwright install <name>`. |

**Login and saved sessions**

| Key | Default | Meaning |
|---|---|---|
| `login_timeout_seconds` | `900` | How long a capture waits for you to finish logging in. |
| `session_reuse` | `true` | Save the login in the macOS Keychain and reuse it until the portal rejects it. `false` means a fresh login on every run. Has no effect outside macOS. |
| `session_reuse_timeout_seconds` | `60` | How long a saved login gets to load the portal's claims list before it counts as rejected. |

**Snapshots**

| Key | Default | Meaning |
|---|---|---|
| `snapshot_dir` | not set | Folder that receives a snapshot after each capture. Not set means no snapshots. See [evidence-integrity.md](evidence-integrity.md). |

**Optional extra requests.** Each one is switched on by a command-line flag; these keys only set its limits.

| Key | Default | Flag | Meaning |
|---|---|---|---|
| `probe_max_requests` | `25` | `--probe-predecessors` | Most requests for earlier versions of reprocessed claims. |
| `recheck_max_requests` | `25` | `--recheck-absent` | Most requests for claims that dropped out of the claims list. |
| `recheck_backoff_hours` | `168` | `--recheck-absent`, `--recheck-lookups` | After a definite 404/403, wait this long before asking for that claim again. |
| `lookup_recheck_max_requests` | `100` | `--recheck-lookups` | Most requests when rechecking claims first found with `--lookup`. |
| `document_max_requests` | `50` | `--documents` | Most document downloads per capture (also caps authorization letters). |
| `document_refetch_days` | `7` | `--documents` | A document stored more recently than this is not downloaded again. |
| `capture_authorizations` | `true` | `--no-authorizations` turns it off | Capture the Authorizations & Referrals list and its decision letters on every capture. |

**Visibility and retention reports**

| Key | Default | Meaning |
|---|---|---|
| `visibility_mass_absence_fraction` | `0.5` | If a claims list is missing more than this fraction of the previous list's claims, it is treated as a partial or different view, and no claim is reported missing because of it. Between 0 (exclusive) and 1. |
| `retention_basis` | `"first_date_of_service"` | What `report retention` counts from: `"first_date_of_service"`, or `"unknown"` to turn the estimate off. |
| `retention_window_months` | `24` | Assumed length of the portal's claim history window. This is an estimate, not a documented BCBSMA rule; see [visibility-and-documents.md](visibility-and-documents.md). |
| `retention_warning_days` | `[90, 60, 30]` | How far ahead `report retention` warns that a claim may leave the window. |
| `portal_timezone` | `"America/New_York"` | Time zone used to interpret the portal's dates. |

**Retry behaviour** (in a `[retry]` table)

| Key | Default | Meaning |
|---|---|---|
| `max_attempts` | `4` | Tries per request (1 to 10). |
| `backoff_base_seconds` | `2.0` | First wait before a retry; it doubles on each further try. |
| `backoff_max_seconds` | `60.0` | Longest wait between retries. |
| `max_retry_after_seconds` | `300.0` | Longest `Retry-After` wait the tool accepts on a rate-limit (429) response; a longer one interrupts the run instead. |
| `consecutive_forbidden_limit` | `2` | Stop after this many 403 responses in a row. A 403 on the claims list itself stops the run at once. |
| `consecutive_failure_limit` | `5` | Stop after this many claims in a row fail. An expired session does not always show up as a 401. |

**Portal addresses.** `portal_start_url`, `api_base`, `eob_document_url`, `authorizations_url`,
`authorization_letter_url` and `pharmacy_documents_url` hold the portal's own addresses, as observed when this
release was written. Change them only if BCBSMA moves an endpoint; see [config.py](../src/bcbsma_archive/config.py).

### Command-line overrides

These `bcbsma capture` flags override the settings above for one run:

| Flag | Overrides |
|---|---|
| `--scope LABEL` | `scope` |
| `--interval SECONDS` | `request_interval_seconds` |
| `--transport request\|page` | `transport` |
| `--browser NAME` | `browser` |
| `--login-timeout SECONDS` | `login_timeout_seconds` |
| `--snapshot-dir PATH` / `--no-snapshot` | `snapshot_dir` |
| `--document-refetch-days DAYS` | `document_refetch_days` |
| `--no-authorizations` | `capture_authorizations` |

`uv run bcbsma capture --help` lists every flag.

### Environment variables

| Variable | Effect |
|---|---|
| `BCBSMA_ARCHIVE` | Archive root, if `--archive` is not given. |
| `BCBSMA_SCHEDULED=1` | Show a notification when a scheduled capture needs you to log in (macOS). Set in the launchd examples. |
| `BCBSMA_ASSUME_GUI=1` | Treat the session as having a desktop, so the browser is opened even when detection says otherwise. |

## Several people

Each MyBlue login sees its own claims, so give each one its own **scope**:

```bash
uv run bcbsma capture                      # the first login, scope "default"
uv run bcbsma capture --scope partner      # a second person's login
```

A saved login belongs to one scope and is never used for another. Reports show each scope separately and name the
member next to it; `uv run bcbsma report members` lists who is in the archive.

## First run

```bash
uv run bcbsma capture --limit 1            # log in, then archive the claims list and one claim
uv run bcbsma capture --resume <run-id>    # finish that run
uv run bcbsma verify                       # check what was stored
```

A browser window opens at the MyBlue portal. Log in and complete MFA there; the capture starts by itself once the
portal shows your claims. On macOS the login is then saved for later runs (see
[authentication.md](authentication.md)). To capture on a schedule, see [scheduling.md](scheduling.md).
