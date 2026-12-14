# bcbsma-claims-archive

A local evidence archive for the claims shown in the Blue Cross Blue Shield of Massachusetts MyBlue member portal.
Each capture keeps exact, point-in-time copies of the portal's claims API responses. You can later see what changed
in a claim (status, amounts, procedure codes, service lines) and when each change was first observed.

It is an evidence preservation tool first and an analysis tool second. You log in yourself in a visible browser;
the tool never stores credentials, tokens or cookies.

This is an independent project. It is not affiliated with, endorsed by or supported by Blue Cross Blue Shield of
Massachusetts. "Blue Cross", "Blue Shield" and "MyBlue" are trademarks of their respective owners. You are responsible
for using it within your plan's and the portal's terms of use.

> **Platform:** this release has only been tested on **macOS (Apple Silicon)**. Saved logins (macOS Keychain),
> scheduled captures (launchd) and login notifications are macOS-only. Other systems are untested, and Windows is not
> supported. See [docs/configuration.md](docs/configuration.md#platform-support).

## Install

Requires macOS, [uv](https://docs.astral.sh/uv/) and Python 3.12+. Clone the repository, then from its folder:

```bash
uv sync
uv run playwright install chromium          # browser build matching the installed Playwright
uv run bcbsma doctor                        # check the setup
```

If the checkout is inside Dropbox, also run `xattr -w com.dropbox.ignored 1 .venv` to keep the virtualenv out of sync.

## Configure

No configuration is needed to start. The archive (SQLite database and raw files) lives in
`~/Library/Application Support/bcbsma-archive/`. Change that with `--archive PATH` or `BCBSMA_ARCHIVE`, but keep it
on a local disk, not in Dropbox or iCloud: a sync client copying a live SQLite database can corrupt it.

Settings go in `<archive>/config.toml`. The one most people want is a folder for read-only, point-in-time copies,
which may be in a synced folder:

```toml
snapshot_dir = "~/Library/CloudStorage/Dropbox/Records/BCBSMA-Claims-Snapshots"
```

[docs/configuration.md](docs/configuration.md) lists every setting, its default, the command-line flags and
environment variables that override it, and how to capture for more than one person.

## Use

```bash
uv run bcbsma capture --limit 1          # first: validate on a single claim
uv run bcbsma capture --resume <run-id>  # then complete that run (or any interrupted run)
uv run bcbsma capture                    # a full capture
uv run bcbsma capture --probe-predecessors  # also request earlier adjustments the index no longer lists (opt-in)
uv run bcbsma capture --scope <label>    # another person's MyBlue login: give each login its own scope

uv run bcbsma capture --documents        # also fetch the SHP listing and each listed claim's document
uv run bcbsma capture --no-authorizations   # skip the Authorizations & Referrals listing and its decision letters
                                         # (both captured by default; every letter is checked on every run)
uv run bcbsma capture --recheck-absent   # also request by number claims no longer in the claims index
uv run bcbsma capture --lookup-file FILE   # also request claim numbers from paper EOBs or provider records
uv run bcbsma capture --lookups-only --lookup-file FILE   # only the index and those numbers (status lookups_only)
uv run bcbsma capture --lookups-only --recheck-lookups   # request again every claim earlier recovered by lookup
uv run bcbsma discover-documents         # record what the portal requests while you open documents by hand
uv run bcbsma ingest-discovery <folder>  # bring a discovery session's documents into the evidence store
uv run bcbsma session status             # is a login saved for reuse (skips MFA until the portal rejects it)
uv run bcbsma session clear              # forget it: the next capture logs in interactively
uv run bcbsma history                    # every run, including failed and interrupted ones
uv run bcbsma claims [--all]             # last observed state of each claim (--all: include probe-recovered)
uv run bcbsma claims --member <name>     # one person (part of the name, or a member suffix)
uv run bcbsma report members             # who is in the archive: scope, member, role, claims listed
uv run bcbsma claim <claim-number>       # observations, versions and field-level changes
uv run bcbsma diff                       # latest two captures of the same scope
uv run bcbsma diff --from <run> --to <run>
uv run bcbsma report denials|amounts|procedures|absent|reprocessed|completeness
uv run bcbsma report visibility|documents|retention   # rolling claim-history window and EOB/SHP documents
uv run bcbsma report authorizations [--changes]   # prior authorizations and referrals as listed, and what changed
                                         # every report and CSV export has MEMBER (and ROLE) next to SCOPE
uv run bcbsma report reprocessed --steps   # every entry, including reversals
uv run bcbsma relink [--rebuild]         # link reprocessed claims across claim numbers (derived data)
uv run bcbsma verify                     # latest run
uv run bcbsma verify --all               # everything, including orphan files and directories
uv run bcbsma export --format csv [--table claims|services|changes|observations|runs]
uv run bcbsma export --format json [--include-raw]
uv run bcbsma snapshot [--run <run>]     # publish a snapshot manually
uv run bcbsma verify-snapshot <folder>   # check a snapshot on its own, no live archive needed
uv run bcbsma verify-snapshot --all      # check every snapshot in snapshot_dir, made by any version
uv run bcbsma backup                     # verified backup of the database into <archive>/backups
uv run bcbsma upgrade --dry-run          # what a new version would change, rehearsed on a scratch copy
uv run bcbsma upgrade                    # apply it: backup, migrate, rebuild links, verify
uv run bcbsma doctor
```

Run IDs can be shortened to a unique prefix (the first 8 characters shown by `history`).

### Exit status

| Code | Meaning |
|---:|---|
| 0 | success (for `capture`: complete and verified) |
| 1 | error |
| 2 | usage or configuration error |
| 10 | capture finished incomplete (some claims failed, or `--limit` applied) |
| 11 | capture interrupted (session expired, rate limited, operator abort, unexpected error) |
| 12 | authentication required (no GUI session, or login not completed in time) |
| 13 | capture failed (claims index missing or invalid) |
| 14 | archive locked by another process |
| 20 | integrity verification failed |
| 30 | `doctor` found a failing check |

## Upgrading

After installing a new version, run `uv run bcbsma upgrade --dry-run` to see what it changes, then
`uv run bcbsma upgrade`. You never need to back up by hand first: any command that upgrades the archive's schema
(including `upgrade` itself) first writes a verified, read-only backup to `<archive>/backups/` and refuses to
migrate if that backup fails. The audit log records which backup preceded each upgrade.

## Documentation

- [docs/configuration.md](docs/configuration.md): installation, platform support, every setting
- [docs/architecture.md](docs/architecture.md): components and data flow
- [docs/database.md](docs/database.md): schema and migrations
- [docs/authentication.md](docs/authentication.md): interactive login, saved sessions (Keychain), and what is
  unverified against the live portal
- [docs/evidence-integrity.md](docs/evidence-integrity.md): byte fidelity, hashes, manifests, snapshots, limitations
- [docs/scheduling.md](docs/scheduling.md): launchd examples
- [docs/security.md](docs/security.md): PHI and credential handling
- [docs/recovery.md](docs/recovery.md): interrupted runs and archive recovery
- [docs/visibility-and-documents.md](docs/visibility-and-documents.md): rolling claim window, EOB/SHP documents,
  retention risk; what is verified about the portal and what is assumed; the Authorizations & Referrals listing
  and decision letters (schema 11)
- [docs/explorer-compatibility-proposal.md](docs/explorer-compatibility-proposal.md): what schemas 7–8 mean for the
  Claims Explorer
- [docs/plan.md](docs/plan.md): implementation plan, API assumptions, test map

## Tests

```bash
uv run pytest            # synthetic data only; never touches the real portal
uv run pytest --cov      # with coverage
```

## License

BSD 3-Clause. See [LICENSE](LICENSE).
