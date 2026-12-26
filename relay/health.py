#!/usr/bin/env python3
"""One-shot relay health summary as JSON: listener heartbeat and
last successful poll, queue pending count, stale claims, last outbox
send. Used by /status direct replies and manual checks."""
import json, os, sys, time

BASE = os.environ.get("TG_RELAY_DIR",
                      os.path.expanduser("~/workspace/telegram-relay"))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def health():
    import fetch as relay
    now = int(time.time())
    state = {}
    try:
        state = json.load(open(os.path.join(BASE, "listener-state.json")))
    except Exception:
        pass
    handled = set()
    try:
        handled = {l.strip() for l in
                   open(os.path.join(BASE, "handled.txt")) if l.strip()}
    except OSError:
        pass
    pending, total = [], 0
    try:
        for line in open(os.path.join(BASE, "queue.jsonl"),
                         encoding="utf-8"):
            if not line.strip():
                continue
            total += 1
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if relay.is_relevant(rec) and \
                    relay.record_key(rec) not in handled:
                pending.append(relay.record_key(rec))
    except OSError:
        pass
    stale_claims = 0
    try:
        for line in open(os.path.join(BASE, "claimed.txt")):
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3 and now - int(parts[1]) >= 1800:
                stale_claims += 1
    except Exception:
        pass
    last_send = None
    try:
        lines = [l for l in open(os.path.join(BASE, "outbox.jsonl"),
                                 encoding="utf-8") if l.strip()]
        if lines:
            last = json.loads(lines[-1])
            last_send = {"ts": last.get("ts"), "ok": last.get("ok"),
                         "method": last.get("method")}
    except Exception:
        pass
    beat_age = now - state["beat_at"] if state.get("beat_at") else None
    ok_age = now - state["last_ok_at"] if state.get("last_ok_at") else None
    return {"listener_alive": beat_age is not None and beat_age < 300,
            "beat_age_secs": beat_age, "last_ok_age_secs": ok_age,
            "cycles": state.get("cycles"), "errors": state.get("errors"),
            "queue_total": total, "pending": len(pending),
            "pending_keys": pending[:20], "stale_claims": stale_claims,
            "last_send": last_send}


if __name__ == "__main__":
    print(json.dumps(health(), ensure_ascii=False))
