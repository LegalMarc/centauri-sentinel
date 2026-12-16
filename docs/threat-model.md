# Threat model

centauri-sentinel is designed for deployment on a **trusted LAN** alongside the printer.
This document describes the attack surface, the mitigations in place, and the steps required
to raise the security bar when exposing the service externally.

---

## Design baseline

The Coolify host and the printer share a trusted LAN. Threat actors on the LAN are not in scope
for v0.1. This is stated explicitly so operators who deviate from the baseline know they are
operating outside the design envelope.

---

## Attack surface

### Status dashboard (`/`, `/snapshot`, `/stream`)

**Reachable by:** Any device that can reach the host on port 8000.

**Default configuration:** No authentication. Any LAN device can view the status page, camera
snapshot, and camera stream.

**Mitigation (optional):** Set `AUTH_USERNAME` and `AUTH_PASSWORD_BCRYPT` to enable login.
Browsers sign in through the `/login` form and get a server-side session
(`sentinel/web/sessions.py`). The cookie holds a random 256-bit token. Only its SHA-256 is
stored, in the `auth_sessions` table, so a copied database cannot be replayed as a cookie.

- **Lifetime.** A session lasts until someone presses **Log out** on the dashboard. The cookie
  is re-issued with a 400-day `Max-Age` (the browser maximum) at most once a day while in use,
  so an active browser stays signed in indefinitely. A session unused for 400 days is pruned.
- **Revocation.** Log out deletes the session row, so the cookie stops working everywhere, not
  just in the browser that clicked the button. **Log out all devices** (button on the settings
  tab, `POST /logout-all`) deletes every session row at once. It requires a valid session or
  Basic credentials, applies the same CSRF origin check as other POSTs, answers 303 to `/login`
  for browsers or `{"status":"ok","revoked":N}` otherwise, 503 if the database delete fails
  (nothing is revoked), and 404 when auth is off. Changing `AUTH_USERNAME` or the password
  signs every session out at the next restart. Log out all devices does not clear the 60-second
  Basic-auth success cache, because Basic credentials are not sessions; rotating the password
  needs a restart, which empties that cache.
- **Unauthenticated responses.** A top-level navigation (`Accept: text/html`) is redirected to
  `/login?next=...`. Any other request that looks like it came from a browser (a `Sec-Fetch-Mode`,
  `Sec-Fetch-Site` or `Sec-Fetch-Dest` header, `X-Requested-With`, or a `sentinel_session`
  cookie that no longer validates) gets `401` with JSON `{"error":"unauthenticated","login":"/login"}`
  and no `WWW-Authenticate` header, so the dashboard's background `fetch()` polling and its
  `<img>` requests to `/stream` and `/snapshot` can never raise the browser's native Basic-auth
  popup. The dashboard's fetch wrapper turns that 401 into a redirect to `/login`. Only clients
  with none of those signals (curl, scripts) receive `401` with the `Basic` challenge.
- **Scripts.** Non-browser clients may send HTTP Basic credentials on each request. That
  authenticates the one request and creates no session. Credentials that passed the bcrypt
  check are cached for 60 seconds (64 entries, keyed by the SHA-256 of the `Authorization`
  header, never the plaintext), so a polling script does not pay bcrypt on every request.
  Failures are never cached.
- **Auth off.** `/login` answers 404, so a LAN host cannot mint session rows with the
  placeholder credentials.
- **Redirects.** The post-login `next` target must be a same-origin path. Anything with
  `//`, a backslash, a control character, a space or a non-ASCII character is replaced by `/`.
- **Public assets.** `GET /static/*` (the vendored UI bundle, font, page CSS and script) is
  served without a session because the login page needs it. It holds no private data;
  the DNS-rebinding host check still applies.
- **Rate limit.** 10 failed credential attempts per client IP per minute. Successes reset it.
- **Cookie flags.** `SameSite=Strict; HttpOnly`, plus `Secure` per `AUTH_COOKIE_SECURE`
  (`auto` adds it when the request arrived over HTTPS).

Accepted risk: a long-lived session on a lost or shared device stays valid until it is logged
out, **Log out all devices** is used from another signed-in browser, or the password is rotated.
There is no per-session list yet.

**Safety guard:** If `EXTERNAL_BIND_ALLOWED` is `false` (default) and the service detects it
is reachable on a non-loopback interface without auth configured, it refuses to start. This
guard is a heuristic based on the bind address — it is not a substitute for correct network
configuration.

### Telegram bot

**Reachable by:** Anyone on Telegram.

**Mitigations:**
- Allowlist enforced on **both** `chat_id` and `user_id`. Messages from unknown chats or users
  are silently ignored.
- Destructive commands (`/stop`) require a `/confirm` within a 30-second window, preventing
  accidental or replayed triggers.
- The bot token is a secret — treat it like a password. Rotate via @BotFather if compromised.
- **Privacy notice:** By default, Telegram notifications upload camera snapshots to Telegram's servers. To opt-out of uploading snapshots while keeping text-only notifications, set `TELEGRAM_SEND_SNAPSHOTS=false`.

### ntfy alerts

**Reachable by:** Anyone who knows the topic URL.

**Mitigations:**
- Treat the topic URL as a secret. A long, random topic name provides obscurity.
- **Safety guard:** The application refuses to start if `ntfy.sh` is configured without an auth token (`NTFY_TOKEN`), preventing unauthenticated public exposures.
- For stronger guarantees, run a self-hosted ntfy instance on the LAN and set `NTFY_TOKEN`.

### Obico ML API (`obico-ml` container)

**Reachable by:** Internal Docker network only.

**Mitigations:**
- The `internal: true` Docker network prevents egress from `obico-ml`. It has no host ports.
- An auth token is generated once by `token-init` and stored in the `ml-token` shared volume.
  `sentinel` sends the token in the `Authorization` header on every request.
- Even with `ML_API_TOKEN=""` (current default, since auth is enforced by the network boundary),
  an attacker who somehow reaches the container cannot reach the wider internet from it.

### Printer MQTT (port 1883)

**Reachable by:** LAN devices.

**Mitigations:**
- The MQTT broker on the Carbon 2 requires the access code (`PRINTER_ACCESS_CODE`) as the
  broker password.
- Every MQTT call is wrapped with a timeout and retry. The client does not expose raw MQTT
  to the application — it wraps commands in typed methods.

### SQLite database

**Reachable by:** Host root (via the `sentinel-data` Docker volume).

**Note:** This is the normal threat model for self-hosted services. The database stores
detection events, pause records, and settings — no credentials or secrets.

---

## Exposing externally — checklist

If you want to make the status dashboard reachable from outside your LAN, complete **all**
of the following before doing so:

- [ ] Enable Basic Auth: set `AUTH_USERNAME` and a strong `AUTH_PASSWORD_BCRYPT`.
- [ ] Set `EXTERNAL_BIND_ALLOWED=true` (the safety guard will block startup otherwise).
- [ ] Put the service behind a TLS-terminating reverse proxy (Coolify / Traefik / nginx).
      The session cookie uses `Secure; HttpOnly; SameSite=Strict` — it is transmitted only
      over HTTPS.
- [ ] Use a strong password (≥ 16 random characters). The bcrypt hash makes offline attacks
      expensive, but a weak password is still a weak password.
- [ ] Restrict Coolify network exposure to 443 only. Do not expose port 8000 directly.
- [ ] Consider IP-allowlisting at the reverse proxy if your client IP is stable.

The camera stream (`/stream`) proxies MJPEG from the printer. If the service is exposed
externally, anyone with valid credentials can watch the live camera feed. This is intentional
but worth noting explicitly.

---

## Non-threats (accepted risks)

| Item | Rationale |
|---|---|
| MQTT traffic is not encrypted | MQTT 3.1.1 on a trusted LAN; Carbon 2 does not support TLS on MQTT in v0.1. Accepted for v0.1; TLS upgrade path exists in MQTT 5. |
| ntfy alert contains a camera snapshot | Snapshot is sent intentionally; use self-hosted ntfy if the image must not leave the LAN. |
| Telegram snapshot in alerts | Same as above; accept, disable Telegram notifications, or opt-out of snapshot uploads by setting `TELEGRAM_SEND_SNAPSHOTS=false`. |
| ML token is a hex string, not a JWT | ML container is on an internal network; the token provides defence-in-depth only. |

---

## Data retention policy

To protect user privacy and limit disk space consumption, the system enforces the following policies:
- **Event history logs:** Metadata about detection events, print states, and system settings are stored indefinitely in the SQLite database to drive the historical analytics dashboard.
- **Snapshots:** Raw camera images are stored on disk in the application data volume. A background cleanup task periodically trims these snapshot files to keep only the most recent `SNAPSHOT_RETENTION_LIMIT` (default: `50`) events, nullifying the paths of older snapshots in the database to prevent orphaned files.

---

## v0.2 candidates

- Add ML-reachability ping to `/readyz` (#15).
- A session list on the dashboard (revoke one device instead of all) (#16).
- Audit log: record all bot commands and who sent them to the database (#17).
- Evaluate MQTT 5 TLS for Carbon 2 when firmware support lands (#18).
