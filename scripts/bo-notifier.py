#!/usr/bin/env python3
"""Bot Office desktop notifier (runs on the owner's Linux laptop as a systemd user service).

Keeps one SSH connection to the Bot Office server open with a key that can run exactly one command (the
read-only feed `python -m botoffice.desktop_notify serve`). Each line the server sends is "a bot needs
something from you"; it becomes a desktop notification (notify-send). Clicking the notification (the banner or
its entry in the notification tray) opens that bot in Bot Office in the default browser.

    bo-notifier.py                 run the loop (the service does this)
    bo-notifier.py --test-local    show a local notification only (checks notify-send and the click action)
    bo-notifier.py --test-remote   ask the server for its test event and show it (checks the whole path)

Config: ~/.config/bot-office-notifier/config.json  {"host", "user", "key", "base_url", optional "known_hosts"}
State:  ~/.local/state/bot-office-notifier/cursor  (last sequence number seen)
No secret is stored here beyond the restricted SSH key named in the config (mode 600).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

CONFIG = Path(os.environ.get("BO_NOTIFIER_CONFIG", "~/.config/bot-office-notifier/config.json")).expanduser()
STATE = Path(os.environ.get("BO_NOTIFIER_STATE", "~/.local/state/bot-office-notifier")).expanduser()
MAX_WAITERS = 40
PING_SECONDS = 15
SILENCE_SECONDS = 150  # the server sends a line at least every ~30 s; longer than this the link is dead


def log(msg: str) -> None:
    print(f"bo-notifier: {msg}", flush=True)


def load_config() -> dict:
    cfg = json.loads(CONFIG.read_text())
    for field in ("host", "user", "key", "base_url"):
        if not cfg.get(field):
            raise SystemExit(f"bo-notifier: {CONFIG} lacks {field!r}")
    key = Path(cfg["key"]).expanduser()
    if key.stat().st_mode & 0o077:
        raise SystemExit(f"bo-notifier: {key} must not be readable by others (chmod 600)")
    cfg["key"] = str(key)
    cfg["known_hosts"] = str(Path(cfg.get("known_hosts") or CONFIG.parent / "known_hosts").expanduser())
    return cfg


def read_cursor() -> str:
    try:
        text = (STATE / "cursor").read_text().strip()
        return text if text.isdigit() else "now"
    except OSError:
        return "now"


def write_cursor(seq: int) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    tmp = STATE / "cursor.tmp"
    tmp.write_text(str(seq))
    tmp.replace(STATE / "cursor")


class Notifier:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.waiters: list[subprocess.Popen] = []
        self.lock = threading.Lock()

    def show(self, title: str, body: str, hash_: str, urgency: str = "normal") -> int:
        """Show one notification; the click action opens the URL. Returns notify-send's start status (0 = shown)."""
        url = f"{self.base_url}/{hash_ or ''}"
        cmd = ["notify-send", "--app-name=Bot Office", f"--urgency={urgency}", "--icon=dialog-information",
               "--action=default=Open in Bot Office", "--wait", title, body]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except OSError as exc:
            log(f"notify-send failed to start: {exc}")
            return 127
        with self.lock:
            self.waiters = [p for p in self.waiters if p.poll() is None]
            while len(self.waiters) >= MAX_WAITERS:
                old = self.waiters.pop(0)
                old.terminate()
            self.waiters.append(proc)
        threading.Thread(target=self._wait_click, args=(proc, url), daemon=True).start()
        time.sleep(0.4)  # a bad session bus makes notify-send exit at once
        code = proc.poll()
        if code not in (None, 0):
            log(f"notify-send exited {code}: {(proc.stderr.read() or '').strip()[:200]}")
            return code
        log(f"notified: {title!r}")
        return 0

    def _wait_click(self, proc: subprocess.Popen, url: str) -> None:
        out, _ = proc.communicate()
        if (out or "").strip() == "default":
            log(f"clicked, opening {url}")
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ssh_cmd(cfg: dict, remote: str) -> list[str]:
    return ["ssh", "-i", cfg["key"], "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={cfg['known_hosts']}", "-T", f"{cfg['user']}@{cfg['host']}", remote]


def handle(line: str, notifier: Notifier) -> int | None:
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    seq = msg.get("seq")
    kind = msg.get("type")
    if kind in ("event", "summary"):
        notifier.show(str(msg.get("title") or "Bot Office"), str(msg.get("body") or ""), str(msg.get("hash") or "#needs"),
                      "critical" if msg.get("kind") == "login" else "normal")
    return seq if isinstance(seq, int) else None


def run_loop(cfg: dict) -> None:
    notifier = Notifier(cfg["base_url"])
    delay = 5
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    while not stop.is_set():
        remote = f"after={read_cursor()}"
        log(f"connecting ({remote})")
        proc = subprocess.Popen(ssh_cmd(cfg, remote), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        last = time.monotonic()
        alive = threading.Event()
        alive.set()

        def watchdog() -> None:
            while alive.is_set():
                time.sleep(10)
                if time.monotonic() - last > SILENCE_SECONDS:
                    log("no data for too long, reconnecting")
                    proc.kill()
                    return
        threading.Thread(target=watchdog, daemon=True).start()

        def ping() -> None:
            # tells the server this notifier is alive: while it hears this, the browser tab does not announce the same items
            while alive.is_set():
                try:
                    proc.stdin.write("\n")
                    proc.stdin.flush()
                except (OSError, ValueError):
                    return
                time.sleep(PING_SECONDS)
        threading.Thread(target=ping, daemon=True).start()
        got_hello = False
        try:
            for line in proc.stdout:
                last = time.monotonic()
                if not got_hello:
                    got_hello = True
                    delay = 5
                    log("connected")
                seq = handle(line, notifier)
                if seq is not None:
                    write_cursor(seq)
                if stop.is_set():
                    break
        finally:
            alive.clear()
            proc.kill()
            err = (proc.stderr.read() or "").strip()[:300]
        log(f"disconnected{': ' + err if err else ''}")
        if stop.wait(delay):
            break
        delay = min(delay * 2, 60)


def main() -> int:
    arg = sys.argv[1] if len(sys.argv) > 1 else ""
    if arg == "--test-local":
        cfg_url = "https://example.invalid"
        try:
            cfg_url = load_config()["base_url"]
        except (OSError, ValueError, SystemExit):
            pass
        return Notifier(cfg_url).show("Bot Office test notification", "Local test. Click to open Bot Office.", "#needs")
    cfg = load_config()
    if arg == "--test-remote":
        res = subprocess.run(ssh_cmd(cfg, "test"), capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            log(f"ssh failed ({res.returncode}): {res.stderr.strip()[:300]}")
            return 1
        notifier, shown = Notifier(cfg["base_url"]), 1
        for line in res.stdout.splitlines():
            if json.loads(line).get("type") == "event":
                shown = notifier.show(json.loads(line)["title"], json.loads(line)["body"], json.loads(line)["hash"])
        if shown == 0:
            time.sleep(1)
        return shown
    run_loop(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
