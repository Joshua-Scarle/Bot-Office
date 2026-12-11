# Remote desktops (per-bot desktops, viewer, remote viewer)

Goal: every bot has its own desktop with a browser it can drive (`desk screenshot|click|type|key|open`),
and the owner can watch it and take over from the Bot-Office page, locally and (when remote access is
on) through Cloudflare Tunnel + Access.

## 1. What existed before this change (audit on the live host, 2026-11-26)

| Piece | State |
| --- | --- |
| Containers | `desktop-1`, `desktop-2` (the configured lease pool), `desktop-3` (another project's container, label `bot-office.owner`), `desktop-4`, `desktop-5` (unused by the app), two exited `*-old-ncache` containers. Image `localhost/light-desktop:v1` (Debian 12: Xvfb, openbox, x11vnc, xdotool, ImageMagick, Epiphany, Chromium, Firefox ESR). Each publishes `127.0.0.1:590N -> 5900`, x11vnc runs with `-nopw` (these hand-made desktops and per-bot ones made before the socket layout stay like this; see section 6). No caps dropped, no CPU limit, 3 GiB memory, `--restart always`. |
| Mapping bot -> desktop | None. `store.claim` leases the first free pool desktop to whichever job starts; with none free the job runs without one. In one day 25+ bots used `desktop-1`/`desktop-2`. A screenshot of `desktop-1` showed tabs left behind by other bots (a third-party login page among them): no isolation of browser state between bots. |
| `desk` | `screenshot`, `click`, `type`, `key`, `open URL` (Epiphany) through `podman exec` on the leased slot. Works: a screenshot of `desktop-1` taken during the audit. |
| Viewer | `GET /v1/desktops`, `POST /v1/desktops/{name}/ticket` (single use, 30 s, `view` or `control`), websocket `/v1/desktops/{name}/vnc` (same-origin, ticket in a subprotocol, view mode filters client input with `ViewFilter`), vendored noVNC, "Desktop" button in the page with "Take over" / "Hand back". Scripted check on localhost: ticket -> websocket -> `RFB 003.008` greeting, a replayed ticket is refused. |
| Remote access | Every websocket is refused through the tunnel (the Access JWT was only checked at the handshake). |
| Host | 6 vCPU, 11 GiB RAM (9 GiB available), no swap. An idle desktop uses ~30 MB, one with a browser 200-600 MB. Listeners on public interfaces: only sshd. |

## 2. Pool or per-bot

43 bots exist; most never touch a desktop. Running 43 desktops all the time is ~1.3 GB idle and
several GB once browsers are open, on a host without swap, so "always-on per bot" is out. A pool is
cheap but mixes browser sessions (logins, cookies, open tabs) between bots, which is the actual
problem.

Chosen: **per-bot desktops with persistent state, started on demand, stopped when idle, with a cap
on how many run at once.** The old lease pool stays as it is (jobs still get `BOT_OFFICE_SLOT`, and
`desk --slot desktop-1` still works for bots that rely on what is logged in there).

- A bot gets a desktop the first time it (or the owner) needs one: `desktop-N` with N from 10 to 99,
  so every existing piece keyed on the `desktop-N` name (tickets, viewer; the legacy TCP port 5900+N) works as is.
  Numbers 1-9 stay reserved for hand-made/pool desktops and are never touched.
- The mapping bot -> N is stored in `<data dir>/desktops.json` and also as container labels
  (`bot-office.bot-id`, `bot-office.kind=per-bot`). A number whose container exists without our label
  for that bot is skipped, so a hand-made container is never adopted or replaced.
- Home directory (browser profile, cookies) on a named volume `bo-desktop-home-<bot id>`; the
  container itself is stopped, not removed, when idle. State survives idle stops, Bot-Office restarts
  and reboots.
- Created from `localhost/light-desktop:v1` (configurable), nothing new to download.
- At most `BOT_OFFICE_DESKTOP_MAX_RUNNING` (default 4) per-bot desktops run at once. When a fifth is
  needed, the least recently used idle one is stopped first; if none is idle the request fails with a
  clear message ("all 4 desktops are in use, try again later").
- Idle stop: a background task (every 60 s) stops a per-bot desktop that has had no `desk` use for
  `BOT_OFFICE_DESKTOP_IDLE_MINUTES` (default 20), no running turn of its bot, and no viewer connected.
  `0` disables idle stop. After a Bot-Office restart, running desktops count as used "now" (grace).
- Restart policy `no` (an idle-stopped desktop must stay stopped). A running desktop survives a
  Bot-Office restart: `podman run`/`start` run in their own transient systemd scope
  (`systemd-run --user --scope`), not in bot-office.service's cgroup (which systemd kills on restart;
  found in the live test). After a reboot desktops are stopped; the next `desk` call or the owner's
  Connect starts them again with their state.
- Rollback: `BOT_OFFICE_DESKTOP_MODE=pool` makes `desk` inside a job use the leased pool desktop again
  (the old behaviour); the per-bot containers are left alone (not even idle-stopped).
- Safety details (from review): container labels win over the registry file (a lost or damaged file is
  rebuilt from them; a mapping onto a container that is not labelled for that bot is dropped); stop and
  start act on the container id from the latest verified listing, never on a name that may have been
  reused; configured pool names are never per-bot desktops; a desktop just started for someone is
  reserved for 2 minutes; a desktop chosen for stopping admits no new viewer; a failed stop fails the
  request instead of exceeding the cap; a cancelled podman command is ended before any guard is released.

Resources per per-bot desktop: `--memory 1536m --cpus 1.5 --pids-limit 1024 --shm-size 256m`
(configurable). Worst case with the cap: 6 GiB, inside the 9 GiB available, leaving the app and the
CLIs room.

## 3. Agent tools

Inside a job, `desk` (no `--slot`) asks the controller for **its bot's own desktop** with the job's
agent token: `POST /v1/agent/desktop`. The controller checks the token, starts or creates the desktop,
waits until its X display is up, records the use, and answers `{"name": "desktop-N", ...}`. `desk`
then runs the command with `podman exec` as before. A bot can only ever get its own desktop (the bot
comes from the token, never from an argument). `--slot <leased pool desktop>` still works.

`desk open URL` (http/https only) opens the URL in Epiphany on the bot's desktop. New:
`desk open` waits briefly for the window so a following `desk screenshot` shows the page.

`desk --slot <leased pool desktop>` asks the same endpoint with `{"slot": ...}` (403 for any slot this
turn did not lease) only for the control state. If the owner is controlling that desktop at that moment,
the answer says so and `desk click/type/key` refuse with "the owner is controlling this desktop; wait for the hand-back" (screenshot and open still
work), so the bot and the owner do not fight over the mouse.

Approvals: `desk click/type/key` stay classed as they are in `approval_classes.py` (unchanged here).

## 4. Owner UI

- "Desktop" panel lists every desktop: per-bot ones as "<bot name> (desktop-N, running/stopped)",
  pool ones as before (with the bot of the job that has it leased).
- Connect is **view only** by default. "Take control" reconnects with a control ticket; a red banner
  "You are controlling <bot>'s desktop" stays visible while in control; "Release" goes back to view.
  "Hand back" (as before) tells the bot that you are done; for a per-bot desktop it goes to that bot.
  The page first releases control and waits until the server confirms nobody controls the desktop; the
  server also refuses a hand-back (409) while a control connection is open, or when `?bot=` no longer
  matches the desktop's bot.
- For a bot's desktop the page asks for the ticket with `?bot=<id>`; the server checks it against a live
  container listing when issuing and again when the websocket is admitted (fails closed if podman cannot
  be listed), so the viewer never opens a desktop that has become something else.
- A stopped per-bot desktop is started by "Connect" (owner API `POST /v1/desktops/{name}/start`).
- Each bot's own desktop can also be opened from the bot's chat ("Desktop" opens with that bot's
  desktop preselected).
- Phone width: the toolbar wraps, the screen scales to fit (`scaleViewport`), the screen height follows
  the viewport.

## 5. Remote viewer over Cloudflare Access

Remote access stays off by default; nothing in this change turns it on. When it is on, the
middleware allows exactly one kind of remote websocket:

1. Path is `/v1/desktops/desktop-N/vnc` (anchored regex). Every other remote websocket is refused (1008).
2. The identity is a **person** (`kind == "user"`) with role `owner`, verified from the Access JWT
   (`via == "jwt"`): RS256 signature against the team's keys, issuer, audience, `exp`/`nbf`/`iat`,
   the email in `owners`. Service tokens (`remote-client`) and shared keys are refused.
3. `Origin` must be exactly `https://<host>` (no cross-site websocket riding on the Access cookie).
4. The ticket is **bound to the identity**: a ticket issued to a remote owner records
   `(remote, email, host)`; a local one records `(local)`. `consume` needs the same binding, the
   same desktop, within 30 s, once. A ticket obtained locally cannot be used remotely or vice versa.
   The ticket POST itself goes through the normal owner checks (JWT + Origin for a POST).
5. While the socket is open the middleware re-checks every 15 s that the identity is still allowed
   (config still on, host still listed, email still an owner, team/audience unchanged) and closes the
   socket (code 1008) at the JWT's `exp`, on revocation, or at the session's end, whichever comes
   first. The session ends 1 hour after it opened unless the owner extends it (0.12.47): **Extend
   session** in the Desktop panel (shown only through remote access) asks for a reason and calls
   `POST /v1/desktops/desktop-N/extend-view`, which adds one step (default +60 min) to that person's
   open sessions of that desktop, up to a hard cap (default 240 min in total). Never automatic; each
   extension is a row in `policy_audit` (tool `view extend`, source `owner`). A local session (SSH
   tunnel) has no time limit. Closing means: the client gets a close frame, the app's receive side gets a
   disconnect, and the app task is cancelled; nothing more is forwarded in either direction.
   Residual: ASGI has no way to abort a websocket transport, so a frame the app had already handed to
   the server before the cut may still be flushed to the client. Such a frame was produced while the
   credential was valid (every frame is checked before it is sent), so this equals it arriving a few
   milliseconds earlier; no frame produced after the cut is forwarded, and no input is accepted after it.
6. The viewer reconnects with a fresh ticket (and so a fresh JWT from Cloudflare) when the owner
   presses Connect again.

Remote-client tokens remain unable to reach any desktop route (`/v1/desktops*` is not in their
allowlist) or any websocket.

## 6. Security posture

- Listeners: Bot-Office on 127.0.0.1:8787 only (unchanged). **New per-bot desktops publish no host port at
  all** (security audit 2026-12-10, C1). x11vnc runs `-rfbport 0 -unixsock /run/bo-vnc/rfb.sock` and the
  socket sits in a bind-mounted directory `<data dir>/desktop-vnc/desktop-N/` (container label
  `bot-office.vnc=unix`). A web page in the owner's browser can therefore not reach it by connecting to
  `127.0.0.1:59NN`, which it could before (x11vnc has no password and accepts WebSocket connections).
  x11vnc still opens a TCP listener *inside* the container's own network namespace (seen in a probe even
  with `-rfbport 0`); that is harmless because nothing is published and the container never uses host networking
  (a test asserts `run_argv` has no `--publish`, `--network host` or `--net=host`). Check with `ss -ltnp`: no `127.0.0.1:59NN` for a new desktop.
- Who can connect to the socket: single-user layout, only the controller's own user (directory `desktop-vnc`
  and `desktop-N` mode 0700). Isolated layout, the controller (group `bo-share`) and the bots user: the
  parent is group `bo-share` 2770, each `desktop-N` is made as the bots user through the launcher
  (`install -d -m 2750 -g bo-share`), and the start script sets the socket to 0660. No other local user. The
  bots user can already `podman exec` into its desktops. The socket path must stay under 100 bytes; a longer
  data dir refuses to start a desktop and says so. A data dir whose path contains `:` or `,` is refused too
  (podman's `--volume` syntax cannot carry it).
- The socket is checked before **every** connect (the proxy and the readiness probe), without following links:
  `desktop-vnc` must be a real directory owned by the controller (in the isolated layout it is created sticky,
  mode 3770, so the bots user cannot rename or delete it); `desktop-N` a real directory (not a link) owned by the
  expected user (the bots user when isolated, else the controller); `rfb.sock` a socket owned by that same user.
  The connection then goes through the directory that was opened and checked (`/proc/self/fd/<fd>/rfb.sock`),
  so a swap after the check cannot redirect it. Any failed check refuses the connection with a clear error and
  never falls back to TCP (the readiness poll treats a refused socket as not ready and logs why). `connect()` resolves the
  name again, so after connecting the socket must still be the same inode and its peer must run as the expected
  user (`SO_PEERCRED`: the controller in the single-user layout, the bots user in the isolated one); otherwise the
  connection is closed and refused. (The child stays bots-owned because rootless podman drops supplementary groups.)
- **Residual, isolated layout (open).** Every bot's desktop runs as the one bots user, so the owner and peer-uid
  checks cannot tell one bot's desktop socket from another's. What stops a bot reaching another bot's desktop:
  only the controller's own gate, since the sockets are in a directory the bots user can traverse; a bot with a
  shell as the bots user (full CLI access) can connect to any desktop socket, or `podman exec` into any desktop,
  exactly as before this change. The checks above stop a bot from redirecting the *controller* to another socket
  or another user's process; they do not separate bots from each other. Per-bot Unix users would be needed for that.
- VNC password: none. The browser never reaches x11vnc directly: only through the authenticated, ticketed
  websocket proxy (ticket, origin, owner/remote-identity checks and the view-only filter are unchanged). The
  proxy and the readiness probe pick the transport **per container** from the label.
- **Residual exposure (open).** (1) A desktop created before this change has no `bot-office.vnc` label and
  keeps publishing `127.0.0.1:59NN` with no password until it is recreated. Bot-Office recreates an
  app-created, labelled desktop when it next *starts* it from stopped (the idle reaper stops them), keeping the
  bot's home volume (`/root`) and resetting anything installed elsewhere in the container to the image. A
  desktop that is running keeps the old exposure until it stops. (2) Desktops the app did not create
  (hand-made `desktop-1`..`desktop-9`, other projects' containers) are never touched and stay open,
  unauthenticated, on loopback TCP. Close them yourself or recreate them without a published port.
- Containers created by Bot-Office: not privileged, `--cap-drop ALL`,
  `--security-opt no-new-privileges`, private network namespace (rootless `slirp4netns`, never host
  network), memory/CPU/pids/shm limits, `--init` (clean stop), labels for ownership. Xvfb runs with
  `-nolisten tcp`.
- Existing containers and images are not modified, restarted, or deleted.

## 7. Configuration (environment)

| Variable | Default | Meaning |
| --- | --- | --- |
| `BOT_OFFICE_DESKTOP_MODE` | `per-bot` | `per-bot` or `pool` (what `desk` uses inside a job without `--slot`) |
| `BOT_OFFICE_DESKTOP_IMAGE` | `localhost/light-desktop:v1` | image for new per-bot desktops |
| `BOT_OFFICE_DESKTOP_MAX_RUNNING` | `4` | per-bot desktops running at once |
| `BOT_OFFICE_DESKTOP_IDLE_MINUTES` | `20` | idle stop (0 = never) |
| `BOT_OFFICE_DESKTOP_MEMORY` | `1536m` | per container |
| `BOT_OFFICE_DESKTOP_CPUS` | `1.5` | per container |
| `BOT_OFFICE_DESKTOP_GEOMETRY` | `1280x800` | screen size |
| `BOT_OFFICE_DESKTOP_SESSION_MINUTES` | `60` | a bot's desktop session (continuous desk use) before it must extend |
| `BOT_OFFICE_DESKTOP_EXTEND_MINUTES` | `60` | one extension step (bot `desk extend`, owner Extend session) |
| `BOT_OFFICE_DESKTOP_MAX_SESSION_MINUTES` | `240` | hard cap in total, for bot sessions and the owner's remote viewing session |

## 7a. Session limits, extensions and the loop stop (0.12.47)

Approved defaults (Nov 26): per-bot desktops, at most 4 running, 20-minute idle stop, 1280x800, no
browser-state copying. A bot's desktop **session** is continuous desk use; 20 minutes with no desk
command (refused ones count as use) start a new one. Every `desk` command inside a turn tells the
controller what it is about to do (`POST /v1/agent/desktop` with the command and a digest of its input,
never the text) and reports each screenshot's digest.

- After `SESSION_MINUTES` the bot's desk commands are refused (429) with the way out:
  `desk extend --reason "<why, and what is left>"` (`POST /v1/agent/desktop/extend`). An extension is
  accepted only while the bot's turn runs, with a reason of at least 10 characters, in the last
  15 minutes of the session (no stacking), one step at a time, up to the hard cap. Nothing extends by
  itself. Every request, granted or refused, is a `policy_audit` row (tool `desk extend`).
- 5 minutes past the limit the reaper stops the desktop even during a turn (not while the owner
  controls it). The idle stop still applies.
- **Loop / no-progress stop**: the same action 8 times in a row (20 for `desk key`) while a screenshot
  during that streak shows the screen unchanged, or 8 identical screenshots in a row over at least
  2 minutes, stops the session and the desktop at once. Repeated clicks the bot never looks at are not
  judged a loop (the session limit bounds them); no desk use for the idle time stops the desktop even
  during a turn
  (`policy_audit` tool `desk session stop`). An extension cannot restart it; desk works again after the
  idle gap. A Next button clicked with the screen changing each time is progress, not a loop.
- The counters live in the controller's memory: a Bot-Office restart starts every session afresh.

## 7b. Desktop input without a card (0.12.47)

`desk click/type/key` on the bot's own desktop run without a card. Typing what may be a secret or
password, input on a shared pool desktop (`--slot`) and printers keep the card (docs/permissions.md).
There is no desk path to the owner's own computer. A click or key that sends, posts, publishes or buys on
a website is marked by the bot with `--sends "<what>"` and asks like any send or post.

## 8. Tests

pytest (`PYTHONPATH=src`): ticket identity binding, remote websocket allowed only for owner + closed at
expiry/revocation/max age, remote-client and shared-key websockets still refused, other remote
websocket paths refused, bot -> desktop mapping (stable, skips foreign containers, range), the
podman command line (limits, caps, no published port, the socket mount), idle shutdown decisions and LRU at the cap,
`desk` resolving the bot's own desktop through the agent API, `desk open`.
