# Bot Office on your laptop (device companion)

This lets Bot Office bots use your laptop **only after you allow it**: one card per task in Bot Office
("Allow for this task"), never because of YOLO. Bots are told to use it only when you ask or a task needs
something that is only on your laptop. The program connects **out** to Bot Office; it opens no port.
It runs as you (no root, no sudo), only while you are logged in.

You need Linux with `python3` 3.10 or newer (`python3 -V`). Nothing else: no pip, no internet during the install.

## Install (about 2 minutes)

1. Copy this whole folder to the laptop, for example to `~/Downloads/laptop`
   (from the server: `scp -r ubuntu@SERVER:bo-runs/device-companion-port/laptop ~/Downloads/`).
2. On the laptop, in a terminal:

   ```sh
   cd ~/Downloads/laptop
   sha256sum -c SHA256SUMS --quiet && echo files OK
   ```

3. In Bot Office (the web page): **Settings > Computers > Add computer**. It shows a one-time code like
   `ABCD-EFGH` (works once, for 10 minutes). Type it into the laptop's terminal; never paste it into a chat:

   ```sh
   ./install.sh --pair ABCD-EFGH
   ```

   It prints `fingerprint: xxxx-xxxx-xxxx-xxxx`.
4. Back in **Settings > Computers**, check that the fingerprint shown there is the same, then press **Activate**.
   Within a few seconds the computer shows **online**.
5. Check on the laptop: `systemctl --user status botoffice-agent` (active, running).

## Using it

- A bot that needs the laptop raises one card: who, which task, what access (read / files / shell), how long.
  **Allow for this task** or **Deny**. The access ends when that task ends (or after 4 hours at most).
- **End grant** (card, sidebar banner or Settings > Computers) stops it at once. **Revoke** cuts the laptop off for good.
- Your laptop refuses some things whatever you allow: `~/.ssh`, keyrings, browser profiles, `rm -rf ~`, disk
  wipes, shutdown... Add your own in `~/.config/botoffice-agent/deny.toml`.
- What ran: Settings > Computers > Audit, and on the laptop `~/.local/bin/botoffice-agent audit`.
- Stop it on the laptop: `systemctl --user stop botoffice-agent` (start it again with `start`).

## Remove

```sh
cd ~/Downloads/laptop && ./uninstall.sh          # add --purge to also remove its settings and audit log
```

Then press **Revoke** for this computer in Settings > Computers.
