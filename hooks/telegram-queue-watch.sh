#!/usr/bin/env bash
set -euo pipefail
source "$HATCH_HOOK_RUNTIME"

# Wake an agent within ~5s when the Telegram listener queue has unhandled
# user messages. The per-minute cron stays as health/recovery backstop.
# Anti-spam: if we already woke for the exact same unhandled set less than
# 180s ago, stay silent (agent is presumably still working on it).

# Listener health (2026-12-29 毛毛方案): check heartbeat in-script, restart
# without waking an agent. Cron backstop降为每小时。
python3 - <<'PYEOF' || true
import json, os, subprocess, time
base = os.path.expanduser('~/workspace/telegram-relay')
if os.path.exists(os.path.join(base, 'listener.stop')):
    raise SystemExit
try:
    st = json.load(open(os.path.join(base, 'listener-state.json')))
    beat = st.get('beat_at', 0)
except Exception:
    beat = 0
if time.time() - beat > 300:
    subprocess.run(['sudo', 'bash', os.path.join(base, 'systemd/install.sh')], timeout=120)
PYEOF

QUEUE="$HOME/workspace/telegram-relay/queue.jsonl"
HANDLED="$HOME/workspace/telegram-relay/handled.txt"
CLAIMED="$HOME/workspace/telegram-relay/claimed.txt"
STATE="$HOME/hooks/state/telegram-queue-watch.json"

result="$(python3 - "$QUEUE" "$HANDLED" "$STATE" "${HATCH_HOOK_DRY_RUN:-0}" "$CLAIMED" <<'PY'
import json, os, sys, time

queue_path, handled_path, state_path, dry = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4] == "1"
claimed_path = sys.argv[5] if len(sys.argv) > 5 else ""

handled = set()
try:
    with open(handled_path) as f:
        handled = {line.strip() for line in f if line.strip()}
except FileNotFoundError:
    pass

# Keys freshly claimed by a worker (claim.py lease, 30 min) are already
# being replied to; do not wake another worker for them. This plus the
# flock-serialized claim is what stops hook/cron duplicate replies.
now = int(time.time())
try:
    with open(claimed_path) as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) == 3:
                try:
                    if now - int(parts[1]) < 1800:
                        handled.add(parts[0])
                except ValueError:
                    continue
except (FileNotFoundError, OSError):
    pass

# Owner ids (for reaction/poll wakes) from local.json next to queue.
owner_ids = set()
try:
    with open(os.path.join(os.path.dirname(queue_path), "local.json")) as f:
        owner_ids = {int(x) for x in json.load(f).get("owner_ids", [])}
except Exception:
    pass

def record_key(rec):
    kind, chat_id = rec.get("kind"), rec.get("chat_id")
    if kind == "edited_message":
        return f"{chat_id}:{rec.get('message_id')}:edit:{rec.get('edit_date')}"
    if kind == "callback_query":
        return f"{chat_id}:callback:{rec.get('callback_id')}"
    if kind == "my_chat_member":
        return f"{chat_id}:my_chat_member:{rec.get('update_id')}"
    if kind in ("message_reaction", "poll", "poll_answer",
                "channel_post", "edited_channel_post"):
        return f"{chat_id}:{kind}:{rec.get('update_id')}"
    return f"{chat_id}:{rec.get('message_id')}"

def wakes(rec):
    kind = rec.get("kind")
    if kind in ("callback_query", "my_chat_member"):
        return True
    if kind in ("message_reaction", "poll_answer"):
        return rec.get("from_id") in owner_ids
    if kind in ("message", "edited_message", "channel_post",
                "edited_channel_post"):
        return bool(rec.get("text") or rec.get("media")
                    or rec.get("location") or rec.get("contact")
                    or rec.get("poll") or rec.get("new_chat_members")
                    or rec.get("pinned_message_id"))
    return False

pending, pending_recs, seen_keys = [], [], set()
try:
    with open(queue_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not wakes(rec):
                continue
            key = record_key(rec)
            if key not in handled and key not in seen_keys:
                seen_keys.add(key)
                pending.append(key)
                pending_recs.append(rec)
except FileNotFoundError:
    print("silent no-queue")
    sys.exit(0)

if not pending:
    print("silent empty")
    sys.exit(0)

# Album debounce (learned from 沐沐): if everything pending is one
# fresh album, wait a few seconds for the rest of the group so the
# agent replies once to the whole album, not to the first photo.
if all(r.get("media_group_id") for r in pending_recs):
    newest = max((r.get("date") or 0) for r in pending_recs)
    if int(time.time()) - newest < 8:
        print("silent album-waiting")
        sys.exit(0)

sig = ",".join(sorted(pending))
now = int(time.time())
last_sig, last_wake = "", 0
try:
    with open(state_path) as f:
        st = json.load(f)
    last_sig, last_wake = st.get("sig", ""), int(st.get("wake_at", 0))
except Exception:
    pass

if sig == last_sig and now - last_wake < 180:
    print("silent already-woke")
    sys.exit(0)

if not dry:
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    with open(state_path, "w") as f:
        json.dump({"sig": sig, "wake_at": now}, f)

print(f"wake {len(pending)}")
PY
)"

decision="${result%% *}"
detail="${result#* }"

if [ "$decision" = "wake" ]; then
  wake "telegram-pending-messages" "{\"pending\": ${detail}}"
else
  silent "telegram-queue-${detail}" '{}'
fi
