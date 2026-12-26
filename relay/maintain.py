#!/usr/bin/env python3
"""Relay housekeeping: archive handled queue records older than
--days (default 30) together with their handled keys, trim oversized
logs, archive old outbox lines. Unhandled records are never touched.
Safe to run weekly from cron; prints a one-line JSON summary."""
import argparse, fcntl, json, os, sys, time

BASE = os.environ.get("TG_RELAY_DIR",
                      os.path.expanduser("~/workspace/telegram-relay"))
sys.path.insert(0, BASE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text); fh.flush(); os.fsync(fh.fileno())
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    import fetch as relay
    cutoff = time.time() - args.days * 86400
    queue_p = os.path.join(BASE, "queue.jsonl")
    handled_p = os.path.join(BASE, "handled.txt")
    handled = set()
    if os.path.exists(handled_p):
        handled = {l.strip() for l in open(handled_p) if l.strip()}
    keep, archive, archived_keys = [], [], set()
    if os.path.exists(queue_p):
        for line in open(queue_p, encoding="utf-8"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                keep.append(line); continue
            key = relay.record_key(rec)
            if key in handled and (rec.get("date") or 0) < cutoff:
                archive.append(line); archived_keys.add(key)
            else:
                keep.append(line)
    summary = {"archived_records": len(archive),
               "kept_records": len(keep), "dry_run": args.dry_run}
    if archive and not args.dry_run:
        os.makedirs(os.path.join(BASE, "archive"), exist_ok=True)
        stamp = time.strftime("%Y-%m-%d")
        with open(os.path.join(BASE, "archive",
                               "queue-%s.jsonl" % stamp), "a",
                  encoding="utf-8") as fh:
            fh.write("\n".join(archive) + "\n")
        _atomic_write(queue_p, "\n".join(keep) + ("\n" if keep else ""))
        _atomic_write(handled_p, "\n".join(
            sorted(handled - archived_keys)) + "\n")
    # Trim logs over 5MB to their last 1MB.
    trimmed = []
    for name in ("listener.log", "typing_keeper.log",
                 "stuck_watchdog.log", "dropped.log"):
        path = os.path.join(BASE, name)
        try:
            if os.path.getsize(path) > 5 * 1024 * 1024 and not args.dry_run:
                with open(path, "rb") as fh:
                    fh.seek(-1024 * 1024, os.SEEK_END)
                    tail = fh.read().split(b"\n", 1)[-1]
                with open(path, "wb") as fh:
                    fh.write(tail)
                trimmed.append(name)
        except OSError:
            pass
    summary["trimmed_logs"] = trimmed
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
