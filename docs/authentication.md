# Authentication

## Workflow

1. `bcbsma capture` creates a run, then opens a **visible** Chromium window. The browser context is non-persistent
   (no profile directory, no tracing, no HAR). It starts either empty or from a [saved session](#saved-sessions).
2. It navigates to `https://member.bluecrossma.com/myclaims`. Without a usable saved session you log in and complete
   MFA yourself. The tool never types into the login form.
3. Login is detected when the portal itself makes a successful `GET …/user-claims/v1/my-claims` (HTTP 200). The
   default wait is 15 minutes (`--login-timeout`).
4. That response body is captured as the run's index evidence (`acquisition = observed`).
5. From that same request, the tool copies the `Authorization`, `X-Client*`, `Accept`, `Origin` and `Referer`
   headers into an in-memory `SessionSecrets` object. The Angular app injects these at runtime;
   Playwright's `APIRequestContext` does not inherit them, so they are supplied explicitly.
6. Claim details are requested one at a time with `X-ClaimNumber`:
   - `--transport request` (default): `context.request.get`, which shares the browser context's cookies.
   - `--transport page`: `fetch()` run inside the portal page, so the browser applies its own Origin, cookies and
     CORS. Use this if the API rejects `request` calls (for example over Origin checks).
7. The browser closes and the in-memory headers are cleared when the run ends.

## Saved sessions

**macOS only.** Saved sessions are held in the macOS Keychain. On other systems every capture needs a full login with
MFA; see [configuration.md](configuration.md#platform-support).

After a successful login the tool keeps the browser's cookies and `localStorage` (Playwright `storage_state`), plus
the portal tab's `sessionStorage`, in the macOS Keychain. Playwright does not capture `sessionStorage`; the tool reads
it from the portal page and restores it into the new tab before the portal's own scripts run (once per tab, so a
value the app later clears is not put back). The portal keeps no token-like key in `localStorage` (checked by key
name on 2026-11-23); judging by key names it appears to be in `sessionStorage` (`loggedinUserApigee`, with
`clientSessionId`). The next capture
opens the browser with all of it and skips the login and MFA, until the portal stops accepting it. The saved
`sessionStorage` also holds the portal's cached page data (including `contactInfo`); it stays in
the Keychain only. Turn this off with `session_reuse = false` in `config.toml`.

### How a saved session is used

1. If the Keychain holds a session for this **scope** and portal host, the browser opens with it. Each scope is a
   separate login, so one scope never uses another's session.
2. It counts only if the portal itself then issues a **200 `my-claims`**, the same test an interactive login must
   pass. That response becomes the run's index evidence, exactly as after a login.
3. Otherwise the saved session is **rejected** within `session_reuse_timeout_seconds` (default 60), without waiting
   the full login timeout:
   - **401 or 403 on `my-claims`:** the portal's API refused it. The saved tokens (`sessionStorage`) are
     **discarded**; the cookies and `localStorage` are kept, since they carry the remembered device.
   - **A login page** that stays up for 10 seconds (the URL's path, query or fragment contains `login`, `signin`,
     `logon`, `mfa` or `otp`): **kept**, since a false match must not destroy a good session. On the live portal
     an unusable session goes `member.bluecrossma.com/myclaims` → `/login` (path match, seen 2026-11-23). (Until
     2026-11-23 a login page discarded the session after 3 seconds.)
   - **Timeout or browser error:** proves nothing about the session, so it is kept. A successful login replaces it.
4. After a rejection the browser closes and a new one opens for an interactive login, **seeded with the saved
   cookies and `localStorage`** (never the saved tokens), so the portal's remembered device (`rememberMe`) may spare
   you MFA even when the session itself is gone. Verified live on 2026-11-23: the portal asked for the password but
   not for MFA. In scheduled mode
   (`BCBSMA_SCHEDULED=1`) the "waiting for you to log in" notification is shown only now, when a login is actually
   needed.
5. After either kind of success the state is saved again, and once more when the run ends, since the portal may
   rotate cookies. If the portal answers a request mid-run with 401, or with a redirect that leaves the API host or
   names a login page, the saved tokens are discarded (cookies and `localStorage` kept) and nothing else is written
   back. The run stops as before (exit 11
   on a 401). The next run needs a login.

A rejected saved session never yields a capture: its index response is not archived, and the run proceeds only on the
fallback login's own 200 index. A session that expires mid-run is handled as any expiry is (below), so the run is
`interrupted`, never silently partial.

### Audit events

| Event | When | Detail (no secret values) |
|---|---|---|
| `session_reused` | the saved session produced the portal's 200 index | `saved_at`, `age_hours`, `cookies` (count), `segment_id` |
| `session_expired` | the saved session was rejected; an interactive login is required | `reason` (`index_http_401`, `index_http_403`, `login_page`, `timeout`, `index_http_<n>`, `index_missing`, `browser_error`), `saved_at`, `age_hours`, `discarded`, `interactive_login_required`, `login_seeded_with_saved_state`, `segment_id`; from the browser also `trail` (each page's host and path, never query or fragment, long opaque path segments shown as `<id>`), `matched` (`path`, `query` or `fragment`, for `login_page`), `elapsed_seconds`, `index_seen` |

`session_expired` is recorded even when the fallback login then fails (exit 12), which is the usual scheduled case.
The capture summary also shows a `login:` line: `saved session reused (saved …)`, `interactive`, or
`interactive (saved session rejected: <reason>)`.
A run with neither event used an interactive login with no saved session (or with `session_reuse = false`).

### Operator commands

```bash
uv run bcbsma session status              # is a session saved for scope 'default', and when
uv run bcbsma session status --scope partner --json
uv run bcbsma session clear               # forget it: the next capture needs a login
```

`status` shows the scope, portal host, when the session was saved, cookie and `localStorage` origin counts, and the
earliest cookie expiry. It never shows values. Neither command opens the archive database. Whether the portal still
accepts the session is only known when the next capture tries it.

### Storage

- Held only in the login Keychain, as generic-password items with service `bcbsma-claims-archive.portal-session`,
  written by `/usr/bin/security`. No new Python dependency.
- **Never on disk in plaintext.** `context.storage_state()` is called with no path, and the dict is passed straight
  to `new_context(storage_state=...)`.
- **Never on a command line.** Values are sent on `security -i`'s stdin. That mode accepts lines of about 4 KB, so
  the compressed, base64-encoded state is split into 2,000-character chunks. Item names are derived from a hash of
  scope and host.
- **Writes are atomic.** Chunks are written under a new generation, then a manifest (saved-at, counts, SHA-256), then
  the state is read back and compared, and only then is the previous generation deleted. A missing chunk or a digest
  mismatch counts as "no session", and the items are removed.
- **`security`'s output is never shown.** A failed `security -i` command echoes its input line (the secret) on
  stderr. Errors report the exit status only.
- A loaded or saved session's values join the scrub list, alongside the copied headers. That covers every cookie
  and `sessionStorage` value of 8+ characters, and each `localStorage` value whose key looks secret (`token`, `auth`, `session`, `id`, …)
  or that is a long unbroken non-URL string. Ordinary settings (a locale, a page URL, text with spaces) are left
  alone, so they are not redacted from preserved failure bodies.
- A locked keychain, a hung `security` (for example an unanswered unlock prompt, 30–60 s timeout) or a missing tool
  counts as "no saved session": the capture falls back to an interactive login. A failed save is reported and
  does not stop the capture. It removes both the new and the previous session, so the next run asks for a login.

## Session expiry

- **HTTP 401** stops the run immediately: status `interrupted`, exit 11. Resume with
  `bcbsma capture --resume <run>`. The saved tokens were discarded, so this needs an interactive login.
- **HTTP 403** on a single claim is recorded as a per-claim failure, since it may be a claim the logged-in user
  cannot view. Two consecutive 403s (`consecutive_forbidden_limit`) stop the run.
- Neither is ever retried in a loop.

## Secrets

- Header values live only in process memory. `SessionSecrets` refuses pickling and renders as
  `<SessionSecrets … values=redacted>`.
- Persisted request metadata records header **names**. It keeps values only for `accept`, `x-clientname`,
  `x-clientversion`, `x-clientlocale` and `x-claimnumber`. `X-ClientSessionId` is treated as a secret.
- Playwright error messages can include a call log that echoes request headers. Every such message is scrubbed
  before it is printed or stored: every known secret value is replaced, plus regex scrubbing of `Bearer …`, JWTs and
  `authorization:`/`cookie:` lines.
- Response `Set-Cookie` headers are never stored (response headers are allowlisted).

## Verified vs. unverified

Verified by automated tests in headless Chromium against a mock portal on `127.0.0.1` (`tests/test_browser.py`):
login detection from the page's own API call, header capture via `request.all_headers()`, both transports, exact
body bytes, scrubbing of transport errors, and an end-to-end capture with no secret in any archive file.

Saved sessions, verified only with fakes and the local mock (`tests/test_session.py`, `tests/test_sessionstore.py`,
`tests/test_browser.py`): reuse, the 401 and login-page rejections, fallback and re-save in Chromium against a
cookie-gated mock; the manager and collector events with `FakePortal`; no saved cookie or `localStorage` value in
the database, archive files, stderr or `session status`; the Keychain store against a simulated `security` and
against a real throwaway keychain file.

**Saved sessions on the live portal (2026-11-23):**

- **Reuse works.** A run logged `session_reused` with no password and no MFA, using a session saved less than a
  minute earlier. Check any run: its summary shows `login: saved session reused (saved …)`, and the run has a
  `session_reused` audit event (`SELECT event_type, detail FROM audit_events WHERE event_type LIKE 'session_%'`).
- **It needs `sessionStorage`.** The first reuse, before `sessionStorage` was saved, was sent to the login page
  with a session only minutes old.
- **The seeded login skips MFA**: password only.
- **The default (login) Keychain works** for save and load from an interactive shell.

Still to check:

- **How long the portal accepts a saved session.** Only reuse within about a minute is verified. Watch `age_hours` on
  `session_reused` and `session_expired`. A failure at about 15 minutes would point at the portal's idle timer
  (`ng2Idle.main.expiry` in the restored `localStorage`).
- Whether an expired session's index is a 401/403 or the login page.
- That the `login_page` test never fires on a valid session (a false match now only costs a login).
- That `security` can read the item from a LaunchAgent without a Keychain prompt (the login keychain must be
  unlocked, which it is in your logged-in session).
- There is no reuse without a GUI session (SSH, LaunchDaemon): the browser is always visible, so such runs still
  exit 12.
- IndexedDB is not saved; nothing so far suggests the portal needs it.

**Login: not verified against the live portal** (needs your login):

- that the portal's `my-claims` URL matches exactly (no query string, same host and path) when loaded from
  `/myclaims`;
- that `context.request` calls with the copied headers are accepted, or whether `--transport page` is required;
- whether the bearer token rotates mid-session (a 401 partway through would show this);
- whether the portal opens SSO in a new tab (handled: detection listens on the whole context);
- WebKit behaviour.

Recommended first runs: `bcbsma capture --limit 1`, inspect `bcbsma claim <n>`, then `--resume` the same run to
finish it.
