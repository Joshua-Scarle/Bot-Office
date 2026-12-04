"""Job-scoped question helper, shared by desk and bot-office-ask."""
import json
import os
import sys
import time
import urllib.error
import urllib.request

USAGE = ("usage: bot-office-ask [--no-wait] '<JSON>'  (or the JSON on stdin)\n"
         "  one question: {\"prompt\": \"...\", \"header\": \"<=12 chars\", \"options\": [{\"label\": \"...\", "
         "\"description\": \"...\"}, ...], \"multiSelect\": false, \"allowCustom\": true}\n"
         "  several in one card: {\"steps\": [<question>, ...]}  (1-{max} questions, 2-8 options each)")


def _http_error(exc):
    """The server's reason for a refused question (e.g. too many questions), not just "HTTP Error 400"."""
    try:
        detail = json.loads(exc.read() or b"{}").get("detail")
    except (ValueError, OSError, AttributeError):
        detail = None
    return f"HTTP {exc.code}: {detail}" if isinstance(detail, str) and detail else str(exc)


def main(args=None):
    args = list(sys.argv[1:] if args is None else args)
    if args and args[0] in ("-h", "--help", "help"):
        from .questions import MAX_STEPS
        print(USAGE.replace("{max}", str(MAX_STEPS)))
        return 0
    no_wait = "--no-wait" in args
    if no_wait:
        args.remove("--no-wait")
    try:
        token = os.environ.get("BOT_OFFICE_AGENT_TOKEN")
        url = os.environ.get("BOT_OFFICE_API_URL")
        if not token or not url or not os.environ.get("BOT_OFFICE_BOT_ID"):
            raise ValueError("BOT_OFFICE_AGENT_TOKEN, BOT_OFFICE_API_URL and "
                             "BOT_OFFICE_BOT_ID are required")
        if len(args) > 1:
            raise ValueError("supply one JSON object on argv or stdin")
        payload = json.loads(args[0] if args else sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("question must be a JSON object")
        payload["blocking"] = not no_wait
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

        def call(path, data=None):
            request = urllib.request.Request(url.rstrip("/") + path, headers=headers,
                                             data=(json.dumps(data).encode()
                                                   if data is not None else None))
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.load(response)

        item = call("/v1/agent/ask", payload)
        if item.get("status") == "routed":
            # Dec 4 2026 policy: a sub-bot's question went to its lead as a bot message; no card to wait for
            lead = item.get("routed_to") or "your lead"
            line = (f"Routed to your lead {lead} (message {item['id']}); their reply arrives as a bot message "
                    f"and wakes you. Finish what doesn't depend on it; waiting is no blocker: end "
                    f"`BOT-OFFICE-STATUS: done — asked {lead}` (on a task: `waiting_on_bot`).")
            if no_wait:  # callers parse stdout as JSON
                print(json.dumps({"id": item["id"], "routed": True, "routed_to": item.get("routed_to")}))
                print(line, file=sys.stderr)
            else:
                print(line)
            return 0
        if item.get("route_error"):
            print(f"bot-office-ask: {item['route_error']} with a card instead", file=sys.stderr)
        if no_wait:
            print(json.dumps({"id": item["id"]}))
            return 0
        while item["status"] == "open":
            time.sleep(0.5)
            item = call("/v1/agent/questions/" + item["id"])
        print(json.dumps({"id": item["id"], "status": item["status"],
                          "skipped": item["status"] == "skipped", "answer": item["answer"]}))
        return 0
    except urllib.error.HTTPError as exc:
        print(f"bot-office-ask: {_http_error(exc)}", file=sys.stderr)
        return 1
    except (ValueError, OSError, urllib.error.URLError) as exc:
        print(f"bot-office-ask: {exc}", file=sys.stderr)
        return 1
