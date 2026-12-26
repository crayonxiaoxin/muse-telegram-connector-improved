#!/usr/bin/env python3
"""Detached media auto-download: fetch.py spawns this for owner-sent
media so the file is already on disk when the watch agent wakes.
Writes inbox/<key>.json sidecar with the local path. Best-effort."""
import json, os, re, sys, time

BASE = os.environ.get("TG_RELAY_DIR",
                      os.path.expanduser("~/workspace/telegram-relay"))
CONNECTOR_BIN = os.environ.get(
    "TG_CONNECTOR_BIN",
    os.path.expanduser("~/workspace/custom-connectors/custom.telegram-bot/bin"))
sys.path.insert(0, CONNECTOR_BIN)
import tg  # noqa: E402


def safe(key):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", key)


def main():
    if len(sys.argv) < 3:
        return 2
    key, file_id = sys.argv[1], sys.argv[2]
    name = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] else "media.bin"
    name = os.path.basename(name) or "media.bin"
    inbox = os.path.join(BASE, "inbox")
    os.makedirs(inbox, exist_ok=True)
    out = os.path.join(inbox, safe(key) + "_" + name)
    result = tg.download_file(file_id, out)
    sidecar = {"key": key, "ok": bool(result.get("ok")),
               "path": out if result.get("ok") else None,
               "bytes": (result.get("result") or {}).get("bytes"),
               "ts": int(time.time()),
               "error": None if result.get("ok") else
               str(result.get("description", ""))[:200]}
    with open(os.path.join(inbox, safe(key) + ".json"), "w",
              encoding="utf-8") as fh:
        json.dump(sidecar, fh, ensure_ascii=False)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
