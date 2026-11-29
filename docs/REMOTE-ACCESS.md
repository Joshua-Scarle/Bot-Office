# Remote access

Two ways to reach Bot-Office from outside the host. Both keep the controller itself on `127.0.0.1:8787`.

1. **Public hostname with a password (0.12.53; passkeys optional, 0.12.52), no Cloudflare.** A reverse proxy (Caddy) on the host serves HTTPS on 443 with a free Let's Encrypt certificate; the owner signs in to the full GUI with a password (or, optionally, a passkey). Works with a free hostname such as `<your-ip-with-dashes>.sslip.io`, no domain to buy. See the next section.
2. **Cloudflare Tunnel + Cloudflare Access** (0.12.23), further below: no inbound port at all, Access in front.

All names below (`office.example.test`, `you@example.test`, `yourteam.cloudflareaccess.com`, `203-0-113-10.sslip.io`) are placeholders. Use your own.

## Public hostname with a password or passkeys (no Cloudflare)

### What is reachable without signing in

Everything on the public hostname needs a credential except:

| Path | What it is |
| --- | --- |
| `/auth/login`, `/auth/set-password`, `/auth/enroll`, `/auth/static/login.js`, `/auth/static/login.css` | The sign-in / set-password / passkey enrollment page (one static page, strict CSP, no inline script). |
| `POST /auth/password/login`, `POST /auth/password/link`, `POST /auth/password/set` | Password sign-in, checking a set-password link, and choosing the password with it. |
| `POST /auth/login/*`, `POST /auth/enroll/*` | The WebAuthn ceremonies (optional passkeys). |

Every `POST /auth/*` is same-origin only (`Origin` must be `https://<host>`), JSON only and rate limited per IP.
| `GET /healthz` | Only `{"ok": true|false}`. The full body (version, jobs, disk) stays on loopback. |

Anything else without a valid session: a browser page load is sent to `/auth/login` (303); every other request gets `401 {"detail": "sign in required"}`; websockets are closed. That covers the GUI page, static files, uploads, attachments, MCP, `/v1/agent/*`, settings and admin routes alike.

The existing `X-Bot-Office-Key` shared key keeps working on the same hostname, with the `remote-client` allowlist unchanged (no GUI, no settings, no passkeys API). Local use over SSH or by bots on loopback is unchanged. A request that carries any proxy header (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`, `X-Forwarded-Host`, `X-Forwarded-Proto`; Caddy always sets the first) is always treated as remote, whatever its Host says, so nothing that came through the proxy can pass as a local request.

### How sign-in works

- **The password is the main way in (0.12.53).** The sign-in page shows one **Password** field and **Sign in** (there is only one GUI user, the owner, so there is no user name). Passkeys are still there as an option under "Other ways to sign in"; nothing asks for a passkey (no browser passkey or QR dialog) unless that button is pressed.
- **Choosing the password is host-initiated.** There is no default and no generated password: on the host, `deploy/remote-access/passkey.py password-link --days 1` makes a one-time link `https://<host>/auth/set-password#code=...` (256-bit code, only its SHA-256 stored, single use, default 1 day and at most 7; a new link expires every older unused one). The page asks for the password twice; it must have at least 12 characters (at most 256), not be on the bundled common-password list (about 30,000 entries of 12+ characters from the SecLists top-1M lists, MIT) and not be one or two characters repeated. A weak password or a typo in the second field keeps the link usable. Saving consumes the link in the same transaction that stores the hash, **ends every session** (a reset means the old password may be known) and signs this browser in. The same command resets a forgotten password.
- **Storage.** Only an argon2id hash (argon2-cffi, RFC 9106 low-memory profile: 3 passes, 64 MiB, 4 lanes) in `passkeys.sqlite3` (0600). The library compares in constant time; when no password is set a dummy hash is still checked, so the answer takes as long. Unicode is NFC-normalized first. The password itself is never written to a file, log or mail.
- **No sign-in slips past a revocation.** Every reset, change, clear, passkey revocation and `logout --all` advances an auth epoch in the same transaction; a sign-in that checked the password (or passkey) before that and finishes after it gets no session.
- **Changing it.** Settings > **Password**: current password, new password twice. Every other session (password or passkey) ends; this browser stays signed in. Wrong current passwords count toward a lockout too (5 within 15 minutes, then 15 minutes). Locally (bearer token) the change ends every session.
- **Passkeys (optional, 0.12.52).** WebAuthn through py_webauthn: relying party id = the public hostname, origin = `https://<hostname>`, user verification (Face ID, fingerprint, device PIN) required, discoverable credentials (no user name to type). Several passkeys can be enrolled (phone, laptop, a security key).
- **Enrollment is host-only.** There is no self-registration. A one-time link is made on the host with `deploy/remote-access/passkey.py enroll --days 1`. It is random (256 bits; only its SHA-256 is stored), single use (the code is consumed in the same transaction that stores the passkey), and expires (default 1 day, at most 7). The code is in the URL fragment (`#code=...`), so it is never sent in a request line or written to a proxy log; the page removes it from the address bar.
- **Sessions.** A random cookie `__Host-bo_session` (`Secure; HttpOnly; SameSite=Strict; Path=/`, no Domain). Only its SHA-256 is stored. It ends after 30 days without use (sliding) and 90 days after sign-in at the latest. Logout (**Sign out** in the sidebar) ends it on the server. Revoking a passkey ends all of its sessions. A revocation made by the CLI is seen within 5 seconds; open streams and the desktop viewer are cut then too. The cookie is removed before a request reaches the app.
- **CSRF.** Every state-changing request needs `Origin: https://<hostname>` **and** the session's CSRF token in `X-Bot-Office-CSRF` (the page reads it from `/v1/remote/whoami`, which only a same-origin script can read). Together with `SameSite=Strict` a cross-site form or fetch cannot change anything.
- **Brute force.** Per client IP: 30 auth requests per 5 minutes, and 5 failed attempts within 15 minutes lock that IP out of the auth endpoints for 15 minutes (429 with `Retry-After`). A valid session is never locked out. The client IP is the last `X-Forwarded-For` hop, which Caddy sets.
- **Global password backoff (0.12.53).** Many addresses guessing a few times each get past a per-IP limit, so wrong passwords from anywhere are counted too: after 10 within an hour, each further attempt must wait 1, 2, 4, ... seconds after the previous one, **at most 60 seconds** (429 with `Retry-After` and "wait N seconds"). That slows a botnet to about one guess a minute, but it can never lock the owner out for good: the wait is capped, the count fades after an hour, a successful sign-in resets it, and a browser that signed in with the password before skips the global wait entirely. That browser carries a "remembered device" cookie `__Host-bo_device` (random id + HMAC with a key kept in the database, 400 days, `Secure; HttpOnly; SameSite=Strict`). It is not a credential (the password is still needed), it is removed before requests reach the app, its age is checked on the server, a device that fails 5 times within an hour loses the exemption, and resetting, changing or clearing the password replaces the HMAC key, which ends every such cookie (the browser that made the change gets a new one). If a new browser is kept waiting by an ongoing attack, a fresh set-password link from the host always works: it is not subject to the global wait, only to the per-IP limit.
- **Security log.** Sign-ins, sign-outs, enrollments, password set / changed, failures, lockouts, backoff waits and bad shared keys go to `<data dir>/remote-security.jsonl` (0600; kinds, IPs and short reasons, never a secret) and to the service log. Only bursts (a lockout, or 20 failures from anywhere within 10 minutes) send an urgent mail through the 0.12.50 path, at most one per kind every 6 hours.
- **Headers.** The GUI keeps its hash-based CSP; the sign-in page has `script-src 'self'` and `frame-ancestors 'none'`. Caddy adds HSTS.

### Setup on the host

1. **DNS.** Use a hostname that points to the host's public IPv4. Without a domain, `sslip.io` works: `203-0-113-10.sslip.io` resolves to `203.0.113.10`.
2. **Caddy** from the official apt repository (see caddyserver.com/docs/install, "Debian, Ubuntu"): `sudo apt install caddy`. Copy `deploy/remote-access/Caddyfile.example` to `/etc/caddy/Caddyfile`, put your hostname in it, `sudo systemctl reload caddy`. Caddy gets the certificate by itself (ports 80 and 443 must be reachable). If you use a firewall, allow 22, 80 and 443 only, and allow 22 **before** enabling it.
3. **Bot-Office.** Tell the service its public hostname, in a local drop-in (not in git):
   ```
   mkdir -p ~/.config/systemd/user/bot-office.service.d
   printf '[Service]\nEnvironment=BOT_OFFICE_PUBLIC_HOST=203-0-113-10.sslip.io\n' > ~/.config/systemd/user/bot-office.service.d/public-host.conf
   systemctl --user daemon-reload && systemctl --user restart bot-office
   ```
   The hostname is added to the remote hostnames; `remote_access.json` is optional for this mode (keep it for a shared key). `"enabled": false` in that file still switches all remote access off, passkeys included.
4. **Set the password.** On the host: `python3 deploy/remote-access/passkey.py password-link --days 1 --out ~/set-password-link.txt` (0600, not printed). Send the link to the owner over a private channel. They open it, choose a password, type it again and tap **Save password and sign in**; they are signed in. Later they sign in at `https://<host>/` with the password. (Optional passkey: `passkey.py enroll --days 1 --name phone`, open that link on the device, **Create a passkey**.)
5. **Check.** `deploy/remote-access/check.sh` reports the loopback listener, the hostname, Caddy, and that an unauthenticated API call answers 401.

### Managing the password, passkeys and sessions

- **Settings, Password** changes the password (see above). **Settings, Passkeys and sessions** lists the passkeys and signed-in sessions; **Revoke** removes a passkey (its sessions end), **End** ends one session.
- On the host: `passkey.py password-link --days 1 [--out FILE]` (set or reset the password), `passkey.py password-clear` (password sign-in off, its sessions end), `passkey.py list` (password set or not, passkeys, sessions, recent links), `passkey.py logout s_... | --all` (end sessions), `passkey.py revoke pk_... | --all`, `passkey.py cancel-codes` (expires every unused link of both kinds).
- Another device: make a new link with `passkey.py enroll` and open it there.
- **Kill switch:** `sudo systemctl stop caddy` (nothing is reachable from outside), or unset `BOT_OFFICE_PUBLIC_HOST` and restart, or `"enabled": false` in `remote_access.json`.

### Threat notes (password and passkey mode)

- The owner session is full Bot-Office control, the same as the local GUI. Anyone who knows the password, or can unlock an enrolled device, can sign in. If the password may be known, reset it (`passkey.py password-link`, which signs everything out) or end all sessions (`passkey.py logout --all`); revoke a lost device's passkey at once (`passkey.py revoke`).
- A password can be phished or reused elsewhere, which a passkey cannot; use one only for Bot-Office (a password manager helps). Online guessing is slowed per IP and globally (above); a 12+ character password that is not on a common list is out of reach of that rate.
- A set-password or enrollment link is a one-time credential until it is used or expires: send it only over a private channel, keep `--days` short, and run `passkey.py cancel-codes` if one leaks. `passkey.py list` shows whether it was used.
- The hostname is public, and so is the sign-in page; everything behind it needs a session. The shared key's threat notes below still apply.

# Cloudflare Tunnel + Cloudflare Access

This lets you open Bot-Office from a phone browser, and lets a Claude Code cloud session call its API, without opening an inbound port and without exposing the controller to the internet.

## Why this design

- **No inbound port.** Bot-Office still listens on `127.0.0.1:8787` only. `cloudflared` on the host connects outbound to Cloudflare and forwards requests to that loopback address.
- **Access in front.** Cloudflare Access (Zero Trust, free plan) asks for a login (or a service token) before a request reaches the tunnel, and adds a signed JSON Web Token (JWT) in the `Cf-Access-Jwt-Assertion` header.
- **Checked again by Bot-Office.** Bot-Office does not trust the tunnel or the headers. For every request that arrived through it, it verifies the JWT itself (RS256 signature against Cloudflare's published keys, issuer, audience, expiry), checks the Host, and maps the identity to a role. Anything that fails is refused, and a broken or missing configuration also refuses (fail closed).
- **Local use is unchanged.** A request is treated as remote when its Host is one of your public hostnames or it carries any Cloudflare header (`Cf-Ray`, `Cf-Connecting-Ip`, `Cf-Access-*`, `Cf-Visitor`). Everything else (the SSH tunnel, bots on loopback) works as before with the bearer token.

## Roles

| Role | Who | What it can do |
| --- | --- | --- |
| `owner` | A person whose email is listed in `owners` and who passed the Access login | The whole GUI and API, with no bearer token. State-changing requests must carry an `Origin` header equal to `https://<host>` (blocks cross-site requests that ride on the browser's cookie). One websocket only: the desktop viewer (`/v1/desktops/desktop-N/vnc`), with the exact `Origin`, a single-use ticket bound to this person, and a socket that is closed at the JWT's expiry, on revocation (re-checked every 15 s) or after 1 hour at most (see `docs/REMOTE-DESKTOPS.md`). |
| `remote-client` | A service token listed in `clients` | Only the routes in the allowlist in `src/botoffice/remote_access.py`: read bots, chat history, jobs, needs-you and assignments; post a chat message; answer a question card; cancel a job; start, stop or reply to an assignment. No settings, no command execution, no bot create or delete, no memory, rules, watchers, uploads, voice, desktops or `/v1/agent/*`. No websockets. |

A job-scoped agent token is a separate thing and is never satisfied by a remote identity.

## Threat notes

- **The owner role through Access equals full Bot-Office control**, including settings and bot configuration. Anyone who can log in as the owner email controls the host's bots. Use a strong login for that email: a hardware key or passkey on the identity provider, and a short Access session duration.
- The `remote-client` role is least privilege for the API, but it can still send chat messages to bots, and bots with full CLI access can run commands on the host. So it limits accidents and direct admin changes; it is not a wall against someone who steals the token. Treat the service token like a password for the whole Bot-Office.
- The service token secret is shown once by Cloudflare. Keep it out of git, chat and logs.
- If you run `cloudflared` as a service, anyone with the host account can read its credentials file. Keep it mode `0600`.
- Bot-Office refuses a remote request when the file is missing or disabled, so a typo in the configuration never opens access.

## Setup (owner, in the Cloudflare dashboard)

1. **Zero Trust.** Create a free Zero Trust account and note your team domain (`yourteam.cloudflareaccess.com`).
2. **Tunnel.** In Networks, Tunnels, create a tunnel and install its connector on the Bot-Office host (the dashboard shows the command). Keep the credentials file on the host, mode `0600`. `deploy/remote-access/cloudflared-config.example.yml` shows the equivalent file-based config.
3. **Public hostname.** Add a public hostname `office.example.test` that points to `http://localhost:8787`.
4. **Access application.** Add a self-hosted application for `office.example.test` with two policies:
   - Allow, include **Emails** = your owner email.
   - Service Auth, include your service token (create it under Access, Service Auth; name it for the client, for example `claude-cloud`).
5. **Copy two values.** The application's **Audience (AUD) tag** and your team domain.
6. **Bot-Office configuration.** On the host, copy `deploy/remote-access/remote_access.example.json` to `<data dir>/remote_access.json` (the controller's private directory when one is set), or point `BOT_OFFICE_REMOTE_ACCESS_FILE` at it. Fill in the team domain, the AUD tag, the hostname, your email under `owners`, and the service token's Client ID (ending in `.access`) under `clients`. Restrict it with `chmod 600`.
7. **Check.** Run `deploy/remote-access/check.sh`. The file is re-read within seconds of a change, so no restart is needed.

## How a Claude Code cloud environment uses the service token

In the cloud environment's settings, add network secrets for your hostname so the sandbox's proxy adds the `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers to requests for that host. The session then calls `https://office.example.test/v1/bots` and never sees the secret. Cloudflare turns those headers into the JWT, and Bot-Office checks it and applies the `remote-client` allowlist.

## Stopgap: a shared key without Cloudflare Access

Cloudflare Access needs the Zero Trust plan, which asks for a card on file even at $0. Until that is set
up, a Claude cloud session can come in through the tunnel with a long random key instead.

- **What it is.** The caller sends `X-Bot-Office-Key: <key>`. `remote_access.json` stores only the key's
  SHA-256, a name and an `expires_at`. A shared key always gets the `remote-client` role and its route
  allowlist; it can never be `owner`, so no GUI, settings or slot exec. The header is removed before the
  request reaches the app.
- **What it exposes.** The hostname is public. Anything without a valid, unexpired key gets 403 from
  Bot-Office. Anyone holding the key can do what `remote-client` can, including chatting with bots that
  have full CLI access, so keep the lifetime short (`--days`, at most 30) and treat the key as a password.
- **Make one (on the host).** `python3 deploy/remote-access/shared_key.py new --host <hostname> --days 5`.
  The key goes to `<data dir>/remote_key.txt` (0600) and is never printed. Copy it into the cloud
  environment's network secret for the hostname, header name `X-Bot-Office-Key`, then `shred -u` the file.
- **Revoke.** `python3 deploy/remote-access/shared_key.py revoke` (effective within 5 seconds), or stop
  `cloudflared` (or Caddy, in the passkey mode). Since 0.12.52 revoking leaves `enabled` as it is. A key also stops working by itself at `expires_at`.
- **Moving to Access.** Add `team_domain`, `audience`, `owners` and `clients` as below, then revoke the
  shared key. Both can run side by side while you switch over.

The tunnel itself can be made from the host without the dashboard:

```
cloudflared tunnel login                      # open the printed URL, pick the zone, Authorize
cloudflared tunnel create bot-office
cloudflared tunnel route dns bot-office <hostname>
```

Then use `deploy/remote-access/cloudflared-config.example.yml` as `/etc/cloudflared/config.yml` and run
`sudo cloudflared service install`. Deploy Bot-Office 0.12.35 or later with the key in place before the tunnel
starts, so no request ever reaches an older build through it.

## Revoking access

- **One client:** delete or rotate the service token in Cloudflare, and remove its entry from `remote_access.json` (effective within seconds, no restart).
- **One person:** remove the email from `owners` and from the Access policy, and end their Access session.
- **Everything:** stop the `cloudflared` service (the kill switch), or set `"enabled": false`. Local access over SSH is not affected.

## Live end-to-end checklist

- [ ] The phone loads the GUI at `https://office.example.test` after the Access login, with no token prompt and the note "Signed in through Cloudflare Access".
- [ ] A request to the hostname without an Access login is blocked at Cloudflare (login page or 403), not by Bot-Office.
- [ ] On the host: `curl -H 'Cf-Ray: x' http://127.0.0.1:8787/v1/bots` (a forged Cloudflare header, no JWT) returns 403.
- [ ] On the host: `curl http://127.0.0.1:8787/healthz` and a bearer-token call still work as before.
- [ ] With the service token: `GET /v1/bots` works and a chat message can be posted; `GET /v1/settings` and `POST /v1/slots/<slot>/exec` return 403.
- [ ] After rotating or deleting the service token, the same call is blocked.
- [ ] `deploy/remote-access/check.sh` reports loopback only.
