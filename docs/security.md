# Security and privacy

All claim data is treated as PHI.

## What the tool does

- Runs locally. It has no telemetry, analytics, crash reporting or cloud services. The only network traffic is the
  browser session with BCBSMA that you start.
- Never stores credentials. You type them into the portal. Bearer tokens and `X-ClientSessionId` stay in process
  memory only (see [authentication.md](authentication.md)) and are scrubbed from every error message.
- Keeps one thing between runs: the browser's cookies and `localStorage` after a login (a "saved session"), so later
  captures can skip MFA until the portal rejects them. They are held **only in the macOS login Keychain**, never in
  the archive, snapshots, Dropbox, logs or any file, and never on a command line. Their values are scrubbed like the
  headers. `bcbsma session status` shows whether one exists and when it was saved; `bcbsma session clear` removes
  it; `session_reuse = false` turns the feature off. Design:
  [authentication.md › Saved sessions](authentication.md#saved-sessions).
- Uses a non-persistent browser context (no profile directory), with no tracing, HAR or screenshots.
- Restricts permissions: archive directories `0700`, the database `0600`, evidence files `0400`, exports `0600`.
- Uses no PHI in filenames: files are named by claim number only, and claim numbers that are not plain
  alphanumeric are hashed.
- Keeps PHI out of logs: terminal progress shows counts and outcomes; audit events record IDs and counts, never
  claim contents.
- Never uploads anything. Snapshots are written only to the `snapshot_dir` you configure.
- `.gitignore` excludes archives, databases, every `*.json` except the sanitized schemas and synthetic fixtures,
  PDFs, images, HAR/trace files, storage-state and cookie files, and `.env` files.

Tests use only fictional data (`tests/synthetic.py`). The two files in `reference/` hold type markers only.
**Never copy real responses into this repository.** Note that the unsanitized originals sit one directory up, in
`tools/`; keep them out of Git and out of AI tools.

## Your responsibilities

- **FileVault.** Turn on FileVault (System Settings › Privacy & Security). `bcbsma doctor` reports its status. Without
  it, anyone with the disk can read the archive.
- **Backups.** The live archive sits outside Dropbox, so it is not backed up automatically. Use Time Machine to an
  **encrypted** destination, and/or configure `snapshot_dir`. For an extra off-machine copy, put snapshots on an
  encrypted APFS volume or an encrypted disk image (`hdiutil create -encryption AES-256 …`).
- **Dropbox.** Snapshots in the Dropbox case folder can be read by everyone the folder is shared with (including
  counsel), and they are PHI. Dropbox encrypts in transit and at rest under Dropbox's keys; it is not end-to-end
  encrypted, and it does not make files immutable or independently timestamped.
- **Shared Mac accounts.** File permissions protect against other non-admin users only, not administrators.
- **What the saved session is, and is not, protected from.** It is a live login to MyBlue: anyone holding it can read
  the claims until the portal expires it. Keychain items are encrypted at rest and need your unlocked login keychain.
  Any program running as your macOS user can still read the item through `/usr/bin/security` without a prompt, so it
  is no protection against other software you run. Clear it (`bcbsma session clear`, or sign out of MyBlue
  elsewhere, if the portal ends sessions server-side) when you no longer need unattended captures, or if the Mac or
  account may be compromised. Time Machine backs up the login keychain encrypted, under your login password.
- **Exports.** CSV/JSON exports are PHI. Treat them like the archive.
- **AI tools.** Do not paste archive contents, exports or snapshots into AI services or tickets.
