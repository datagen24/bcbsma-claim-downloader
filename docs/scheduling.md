# Scheduling with launchd

**macOS only.** Scheduling uses launchd, and unattended runs depend on a saved login held in the macOS Keychain.
There are no examples for other systems; see [configuration.md](configuration.md#platform-support).

Nothing is scheduled automatically. Example LaunchAgents are in `examples/launchd/`.

MFA is never bypassed. Scheduled runs depend on a [saved session](authentication.md#saved-sessions) from an earlier
login:

- **Saved session accepted.** The browser opens, the portal loads without a login, and the capture runs unattended.
  The run records `session_reused`. Keep one interactive capture (for example `bcbsma capture` by hand) between
  expiries to refresh it; `bcbsma session status` shows when it was saved.
- **Saved session rejected, or none saved.** As a LaunchAgent in your logged-in (Aqua) session, `bcbsma capture`
  records `session_expired` when a saved session was rejected. It then shows a macOS notification ("Scheduled claims
  capture is waiting for you to log in") and opens the browser for a login with MFA. A rejection is decided within
  `session_reuse_timeout_seconds` (default 60). If you do not log in within `login_timeout_seconds`, the run is
  recorded as `interrupted` and the command exits **12**. Your login saves a new session for the following runs.
- With no GUI session (for example over SSH, or as a LaunchDaemon), it does not open a browser, even with a saved
  session. It records an `interrupted` run and exits **12** (authentication required).

Every outcome stays visible in `bcbsma history` and in the launchd log files.

## Install an example

```bash
cp examples/launchd/com.example.bcbsma.capture.weekly.plist ~/Library/LaunchAgents/
# edit paths inside the plist first (WorkingDirectory, log paths)
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.bcbsma.capture.weekly.plist
launchctl print gui/$(id -u)/com.example.bcbsma.capture.weekly     # check it loaded
launchctl kickstart gui/$(id -u)/com.example.bcbsma.capture.weekly # run now
```

Remove it with `launchctl bootout gui/$(id -u)/com.example.bcbsma.capture.weekly`.

Notes:

- Use a **LaunchAgent** (`~/Library/LaunchAgents`), not a LaunchDaemon. Only an agent runs in your GUI session.
- launchd's default `PATH` is minimal. The examples call `/opt/homebrew/bin/uv` by absolute path and set `PATH`.
- `BCBSMA_SCHEDULED=1` turns on the notification. It is shown only when a login is actually needed.
- The Keychain must be unlocked for the saved session to be read. It is while you are logged in. A locked keychain
  is treated as "no saved session".
- Logs contain progress counts and claim numbers, never claim contents or secrets. Keep them in a private directory.
- If the Mac is asleep at the scheduled time, launchd runs the job when it wakes.
