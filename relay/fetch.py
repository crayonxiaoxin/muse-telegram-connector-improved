#!/usr/bin/env python3
"""Fetch new Telegram updates into a local queue file.

Designed to be run from inside a Muse agent turn (a scheduled watch
task, for example), because only agent turns can use the connector
credential. Appends compact records to queue.jsonl, persists the
getUpdates offset in state.json, and prints a digest. Each fresh
relevant message gets a 👀 reaction at once (read receipt) and, when a
reply is plausible, a typing indicator kept alive by a detached
typing_keeper.py until the message is marked handled, plus a detached
stuck_watchdog.py that posts one hint into the chat if the message is
still unhandled after a few minutes (the classic case is the agent
being frozen on a user approval prompt that only exists in the host
app, so the chat would otherwise see the bot read, type, then vanish):

- "NONE" when nothing relevant arrived
- "RELEVANT <n>" plus one compact line per relevant update
- "ERROR <description>" (exit 1) when the API call failed; the offset
  is not advanced in that case

Relevant means: any update in a group/supergroup chat, any private
message to the bot, any my_chat_member change (bot added/removed),
any message from another bot, and anything mentioning the bot.

Private chats can optionally be restricted to the owner: set
"owner_ids" in local.json (or TG_OWNER_IDS) to the Telegram user
id(s) allowed to talk to the bot privately. Private messages from
anyone else are then dropped silently — no 👀 reaction, no typing
indicator, no queue entry; they are appended to dropped.log in the
relay directory instead, so the owner can review them later. When
owner_ids is not configured, every private message counts as
relevant (the original behaviour).

Group chats can likewise be restricted with "group_ids" in
local.json (or TG_GROUP_IDS): messages from groups that are not
listed are dropped the same silent way. my_chat_member events are
never dropped, so the watch still notices (and can report) when the
bot is added to a new group — that is also how the owner learns the
new group's id to allowlist it. When group_ids is not configured,
every group the bot belongs to counts (the original behaviour).

Setup: tell the scripts who your bot is in a local.json file placed
in the relay directory (TG_RELAY_DIR, where queue.jsonl lives), e.g.
{"bot_username": "your_bot_username", "bot_id": 123456789,
"bot_name_keywords": ["your", "bot", "nicknames"],
"owner_ids": [123456789], "group_ids": [-123456789]}, with the
values from `tg.py get-me`. That file is local-only and never
committed; the same keys can also come from TG_BOT_USERNAME /
TG_BOT_ID / TG_BOT_NAME_KEYWORDS / TG_OWNER_IDS / TG_GROUP_IDS
(comma-separated) environment variables, which take precedence.
Point TG_CONNECTOR_BIN at the folder holding tg.py if you placed it
somewhere else.
"""
import fcntl
import json
import os
import sys

CONNECTOR_BIN = os.environ.get(
    "TG_CONNECTOR_BIN",
    os.path.expanduser("~/workspace/custom-connectors/custom.telegram-bot/bin"),
)
sys.path.insert(0, CONNECTOR_BIN)
import tg  # noqa: E402

BASE = os.environ.get(
    "TG_RELAY_DIR", os.path.expanduser("~/workspace/telegram-relay"))
STATE = os.path.join(BASE, "state.json")
QUEUE = os.path.join(BASE, "queue.jsonl")
DROPPED = os.path.join(BASE, "dropped.log")


def load_local_config() -> dict:
    """Bot identity for this deployment; never committed to the repo.

    Precedence: TG_BOT_USERNAME / TG_BOT_ID / TG_BOT_NAME_KEYWORDS
    environment variables, then local.json in the relay directory,
    then local.json next to this script. Missing values fall back to
    the placeholders below, which match nothing.
    """
    cfg = {}
    for path in (os.path.join(BASE, "local.json"),
                 os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "local.json")):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cfg.update(json.load(fh))
        except Exception:
            pass
    if os.environ.get("TG_BOT_USERNAME"):
        cfg["bot_username"] = os.environ["TG_BOT_USERNAME"]
    if os.environ.get("TG_BOT_ID"):
        try:
            cfg["bot_id"] = int(os.environ["TG_BOT_ID"])
        except ValueError:
            pass
    if os.environ.get("TG_BOT_NAME_KEYWORDS"):
        cfg["bot_name_keywords"] = [
            w.strip() for w in
            os.environ["TG_BOT_NAME_KEYWORDS"].split(",") if w.strip()]
    if os.environ.get("TG_OWNER_IDS"):
        ids = []
        for w in os.environ["TG_OWNER_IDS"].split(","):
            try:
                ids.append(int(w.strip()))
            except ValueError:
                pass
        if ids:
            cfg["owner_ids"] = ids
    if os.environ.get("TG_GROUP_IDS"):
        ids = []
        for w in os.environ["TG_GROUP_IDS"].split(","):
            try:
                ids.append(int(w.strip()))
            except ValueError:
                pass
        if ids:
            cfg["group_ids"] = ids
    return cfg


_CONFIG = load_local_config()
BOT_USERNAME = _CONFIG.get("bot_username", "your_bot_username")
BOT_ID = int(_CONFIG.get("bot_id", 0) or 0)

# Optional: words that count as naming the bot in group text (its
# display name, for example). A group message from another bot that
# mentions the bot by @username or by one of these words also gets the
# typing indicator.
BOT_NAME_KEYWORDS = tuple(_CONFIG.get("bot_name_keywords", ()))

# Optional: Telegram user ids allowed to talk to the bot in private
# chats (normally just the owner). Empty = no restriction. When set,
# private messages from anyone else are dropped silently; see
# is_owner_dropped.
OWNER_IDS = set()
for _x in _CONFIG.get("owner_ids", ()):
    try:
        OWNER_IDS.add(int(_x))
    except (TypeError, ValueError):
        pass

# Optional: group/supergroup chat ids the bot should watch. Empty =
# no restriction. When set, messages from other groups are dropped
# silently; see is_group_dropped.
GROUP_IDS = set()
for _x in _CONFIG.get("group_ids", ()):
    try:
        GROUP_IDS.add(int(_x))
    except (TypeError, ValueError):
        pass


def load_offset() -> int:
    try:
        with open(STATE, "r", encoding="utf-8") as fh:
            return int(json.load(fh).get("offset", 0))
    except Exception:
        return 0


def save_offset(offset: int) -> None:
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"offset": offset}, fh)
    os.replace(tmp, STATE)


def _media(msg: dict):
    """Attachment descriptor for a message, or None for plain text.

    Without this, a photo/document/voice message lands in the queue as
    text=None and its file_id is lost forever (the offset has already
    advanced, and the Bot API has no history lookup), so the agent can
    never download or even identify the attachment. For photos the
    largest size is kept. Download with tg.py download-file --file-id.
    """
    for kind in ("photo", "document", "sticker", "voice", "video",
                 "video_note", "animation", "audio"):
        obj = msg.get(kind)
        if not obj:
            continue
        if kind == "photo":  # list of PhotoSize, ascending
            obj = max(obj, key=lambda s: s.get("file_size") or 0)
        return {
            "type": kind,
            "file_id": obj.get("file_id"),
            "file_unique_id": obj.get("file_unique_id"),
            "width": obj.get("width"),
            "height": obj.get("height"),
            "duration": obj.get("duration"),
            "file_size": obj.get("file_size"),
            "mime_type": obj.get("mime_type"),
            "file_name": obj.get("file_name"),
            "emoji": obj.get("emoji"),
        }
    return None


def _sender_fields(sender: dict) -> dict:
    return {
        "from_id": sender.get("id"),
        "from_name": sender.get("first_name"),
        "from_username": sender.get("username"),
        "from_is_bot": sender.get("is_bot", False),
    }


def compact(update: dict) -> dict:
    """Flatten one update into a queue record, preserving everything
    the watch agent needs to act without the raw update: media file_id,
    album grouping, entities, quote/reply context, forward origin,
    location/contact/poll, callback data and reactions.
    (2026-12-25 upgrade; earlier versions dropped most of this.)"""
    kind = next((k for k in ("message", "edited_message", "channel_post",
                             "edited_channel_post", "callback_query",
                             "message_reaction", "my_chat_member",
                             "poll", "poll_answer") if k in update),
                "other")
    record = {"update_id": update.get("update_id"), "kind": kind,
              "message_id": None, "date": None, "chat_id": None,
              "chat_type": None, "chat_title": None, "thread_id": None,
              "from_id": None, "from_name": None, "from_username": None,
              "from_is_bot": False, "text": None, "media": None,
              "edit_date": None, "new_chat_members": []}

    if kind == "callback_query":
        cb = update["callback_query"] or {}
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        # The clicked button's visible label (not the internal
        # callback_data code) so feedback can say 已选：<label>.
        label = None
        keyboard = (msg.get("reply_markup") or {}).get(
            "inline_keyboard") or []
        for row in keyboard:
            for btn in row or []:
                if btn.get("callback_data") == cb.get("data"):
                    label = btn.get("text")
                    break
            if label:
                break
        record.update(_sender_fields(cb.get("from") or {}))
        record.update({
            "callback_id": cb.get("id"), "callback_data": cb.get("data"),
            "callback_label": label,
            "inline_message_id": cb.get("inline_message_id"),
            "message_id": msg.get("message_id"),
            "date": msg.get("date"), "chat_id": chat.get("id"),
            "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "thread_id": msg.get("message_thread_id"),
            "text": msg.get("text") or msg.get("caption"),
            "message_is_caption": bool(msg.get("caption")),
            "message_entities": (msg.get("entities")
                                 or msg.get("caption_entities")),
            "media": _media(msg),
        })
        return record

    if kind == "message_reaction":
        mr = update["message_reaction"] or {}
        chat = mr.get("chat") or {}
        record.update(_sender_fields(mr.get("user") or {}))
        record.update({
            "message_id": mr.get("message_id"), "date": mr.get("date"),
            "chat_id": chat.get("id"), "chat_type": chat.get("type"),
            "chat_title": chat.get("title"),
            "old_reaction": mr.get("old_reaction"),
            "new_reaction": mr.get("new_reaction"),
        })
        return record

    if kind in ("poll", "poll_answer"):
        obj = update[kind] or {}
        record.update(_sender_fields(obj.get("user") or {}))
        record.update({"poll_id": obj.get("id") or obj.get("poll_id"),
                       "poll": obj if kind == "poll" else None,
                       "option_ids": obj.get("option_ids")})
        return record

    if kind == "my_chat_member":
        mcm = update["my_chat_member"] or {}
        chat = mcm.get("chat") or {}
        record.update(_sender_fields(mcm.get("from") or {}))
        record.update({
            "date": mcm.get("date"), "chat_id": chat.get("id"),
            "chat_type": chat.get("type"), "chat_title": chat.get("title"),
            "text": "my_chat_member: " + json.dumps(
                mcm.get("new_chat_member", {}), ensure_ascii=False)[:300],
            "old_chat_member": mcm.get("old_chat_member"),
            "new_chat_member": mcm.get("new_chat_member"),
        })
        return record

    msg = update.get(kind) or {}
    chat = msg.get("chat") or {}
    reply = msg.get("reply_to_message") or {}
    record.update(_sender_fields(msg.get("from") or {}))
    record.update({
        "message_id": msg.get("message_id"), "date": msg.get("date"),
        "chat_id": chat.get("id"), "chat_type": chat.get("type"),
        "chat_title": chat.get("title"),
        "thread_id": msg.get("message_thread_id"),
        "text": msg.get("text") or msg.get("caption"),
        "media": _media(msg),
        "media_group_id": msg.get("media_group_id"),
        "entities": msg.get("entities") or msg.get("caption_entities"),
        "reply_to_message_id": reply.get("message_id"),
        "reply_to_from_id": (reply.get("from") or {}).get("id"),
        "reply_to_from_username": (reply.get("from") or {}).get("username"),
        "reply_to_text": (reply.get("text") or reply.get("caption")
                          or "")[:500] or None,
        "reply_to_media": _media(reply) if reply else None,
        "quote_text": (msg.get("quote") or {}).get("text"),
        "forward_origin": msg.get("forward_origin"),
        "via_bot_username": (msg.get("via_bot") or {}).get("username"),
        "location": msg.get("location"), "venue": msg.get("venue"),
        "contact": msg.get("contact"), "poll": msg.get("poll"),
        "dice": msg.get("dice"),
        "edit_date": msg.get("edit_date"),
        "new_chat_members": [m.get("username")
                             for m in msg.get("new_chat_members", [])],
        "left_chat_member": (msg.get("left_chat_member") or {}).get(
            "username"),
        "pinned_message_id": (msg.get("pinned_message") or {}).get(
            "message_id"),
    })
    return record


def record_key(record: dict) -> str:
    """Stable handled/claim key for a queue record. Single source of
    truth shared by hook, cron prompt and typing/watchdog keepers."""
    kind = record.get("kind")
    chat_id = record.get("chat_id")
    if kind == "edited_message":
        return "%s:%s:edit:%s" % (chat_id, record.get("message_id"),
                                  record.get("edit_date"))
    if kind == "callback_query":
        return "%s:callback:%s" % (chat_id, record.get("callback_id"))
    if kind == "my_chat_member":
        return "%s:my_chat_member:%s" % (chat_id, record.get("update_id"))
    if kind in ("message_reaction", "poll", "poll_answer",
                "channel_post", "edited_channel_post"):
        return "%s:%s:%s" % (chat_id, kind, record.get("update_id"))
    return "%s:%s" % (chat_id, record.get("message_id"))


def is_owner_dropped(record: dict) -> bool:
    """Private chat from a non-owner while owner_ids is configured.

    Such messages are dropped silently: no 👀 reaction, no typing
    indicator, no queue entry (they land in dropped.log instead).
    Group chats and my_chat_member events are never dropped here.
    """
    if not OWNER_IDS:
        return False
    if record.get("from_id") == BOT_ID:
        return False
    if record.get("kind") in ("my_chat_member", "poll", "poll_answer"):
        return False
    if record.get("chat_type") != "private":
        return False
    return record.get("from_id") not in OWNER_IDS


def is_group_dropped(record: dict) -> bool:
    """Group message from a group not in group_ids, when configured.

    Dropped just as silently as a non-owner private message.
    my_chat_member events are never dropped: the watch must still
    notice when the bot is added to a new group (and learn its id).
    Private chats are governed by is_owner_dropped instead.
    """
    if not GROUP_IDS:
        return False
    if record.get("from_id") == BOT_ID:
        return False
    if record.get("kind") == "my_chat_member":
        return False
    if record.get("chat_type") not in ("group", "supergroup"):
        return False
    return record.get("chat_id") not in GROUP_IDS


def is_dropped(record: dict) -> bool:
    return is_owner_dropped(record) or is_group_dropped(record)


def is_relevant(record: dict) -> bool:
    if record["from_id"] == BOT_ID:
        return False
    if record["kind"] in ("my_chat_member", "callback_query"):
        return not is_dropped(record)
    if record["kind"] == "message_reaction":
        # Only the owner's reactions are instructions; everyone
        # else's are noise that would wake an agent for nothing.
        return bool(OWNER_IDS) and record.get("from_id") in OWNER_IDS
    if record["kind"] in ("poll", "poll_answer"):
        return bool(OWNER_IDS) and record.get("from_id") in OWNER_IDS
    if is_dropped(record):
        return False
    if record["chat_type"] in ("group", "supergroup", "private",
                               "channel"):
        return True
    if record.get("from_is_bot"):
        return True
    if record.get("text") and ("@" + BOT_USERNAME) in record["text"]:
        return True
    return False


def needs_typing(record: dict) -> bool:
    """Whether an incoming relevant message should show typing at once.

    Private chats always (when owner_ids is configured, non-owner
    private messages have already been dropped before this point). In
    groups only when a human writes or the bot is named, so other
    bots' routine acknowledgements don't flash a typing indicator for
    a message that will get no reply.
    """
    if record.get("kind") not in ("message", "edited_message",
                                  "callback_query") \
            or not record.get("message_id"):
        return False
    if record.get("chat_type") == "private":
        return True
    if record.get("chat_type") in ("group", "supergroup"):
        if not record.get("from_is_bot"):
            return True
        text = record.get("text") or ""
        if ("@" + BOT_USERNAME) in text:
            return True
        low = text.lower()
        if any(word in low for word in BOT_NAME_KEYWORDS):
            return True
    return False


def signal_typing(record: dict) -> None:
    """Best-effort typing indicator the moment a relevant message lands.

    Telegram typing lasts ~5s but agent turns take minutes, so spawn a
    detached keeper (typing_keeper.py, placed next to this script's
    data directory) that refreshes it until the message is marked
    handled. Never blocks the fetch loop.
    """
    import subprocess
    if not needs_typing(record):
        return
    key = record_key(record)
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE, "typing_keeper.py"),
             str(record["chat_id"]), key],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:
        pass


def signal_watchdog(record: dict) -> None:
    """Best-effort stuck watchdog the moment a relevant message lands.

    Spawns a detached stuck_watchdog.py (placed next to this script's
    data directory) that watches this one message: if it is still
    unhandled after a few minutes it posts one hint into the chat,
    and it exits as soon as the message is marked handled. Same
    population as the typing keeper (messages that may get a reply).
    Never blocks the fetch loop.
    """
    import subprocess
    if not needs_typing(record):
        return
    key = record_key(record)
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE, "stuck_watchdog.py"),
             str(record["chat_id"]), key],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:
        pass


def mark_read(record: dict) -> None:
    """Best-effort 👀 reaction on a message just pulled (read receipt).

    Failures are ignored so a reaction problem never blocks the
    fetch loop. Callback queries are answered at once (generic ack)
    so the button spinner stops; the watch agent edits the message
    with the real outcome afterwards.
    """
    if record.get("kind") == "callback_query" and record.get("callback_id"):
        if record.get("_callback_acked"):
            return
        try:
            tg.call("answerCallbackQuery",
                    {"callback_query_id": record["callback_id"],
                     "text": "收到啦，处理中…"}, _retries=0)
        except Exception:
            pass
        return
    if record.get("kind") not in ("message", "edited_message") \
            or not record.get("message_id"):
        return
    try:
        tg.call("setMessageReaction", {
            "chat_id": record["chat_id"],
            "message_id": record["message_id"],
            "reaction": [{"type": "emoji", "emoji": "👀"}],
        })
    except Exception:
        pass



DIRECT_COMMANDS = ("/ping", "/help", "/status")


def direct_command(record: dict):
    """Zero-LLM direct replies for owner private /ping /help /status
    (learned from 毛毛's audit): instant, free, and they still work
    when the agent layer is busy. Returns reply text or None."""
    if record.get("kind") != "message":
        return None
    if record.get("chat_type") != "private":
        return None
    if OWNER_IDS and record.get("from_id") not in OWNER_IDS:
        return None
    text = (record.get("text") or "").strip().lower()
    cmd = text.split()[0].split("@")[0] if text else ""
    if cmd not in DIRECT_COMMANDS:
        return None
    if cmd == "/ping":
        return "pong ♡ 萌萌在呢，监听正常。"
    if cmd == "/help":
        return ("直接说话就行，私聊等同主聊天♡\n"
                "/ping 测活 · /status 状态 · /tasks 任务 · /yangmao 羊毛\n"
                "/checkin 签到 · /photo 美照 · /usage 额度 · /stop 停止\n"
                "发图、文件、语音都可以，萌萌会自动下载看。")
    # /status
    try:
        import health as _health
        h = _health.health()
        return ("监听：%s（心跳 %s 秒前，最近成功拉取 %s 秒前）\n"
                "队列待处理：%d 条 · 过期认领：%d\n"
                "最近发送：%s" % (
                    "正常" if h["listener_alive"] else "异常",
                    h["beat_age_secs"], h["last_ok_age_secs"],
                    h["pending"], h["stale_claims"],
                    h["last_send"] or "无"))
    except Exception:
        return "状态自检暂时读不到，萌萌去看看监听。"


def handle_direct(record: dict) -> bool:
    """Answer a direct command in the listener and mark it handled
    so no agent turn also replies. Returns True when handled."""
    reply = direct_command(record)
    if reply is None:
        return False
    key = record_key(record)
    # Mark handled first (under the claim lock) so the 5s hook does
    # not wake an agent for a message already answered here.
    try:
        lock_fh = open(os.path.join(BASE, "claim.lock"), "a+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        handled_path = os.path.join(BASE, "handled.txt")
        existing = set()
        try:
            existing = {l.strip() for l in open(handled_path) if l.strip()}
        except OSError:
            pass
        if key not in existing:
            with open(handled_path, "a", encoding="utf-8") as fh:
                fh.write(key + "\n"); fh.flush(); os.fsync(fh.fileno())
        fcntl.flock(lock_fh, fcntl.LOCK_UN); lock_fh.close()
    except OSError:
        pass
    result = tg.call("sendMessage", {
        "chat_id": record["chat_id"], "text": reply,
        "reply_parameters": {"message_id": record["message_id"]}})
    try:
        tg.outbox_record("sendMessage(direct)", record["chat_id"],
                         result, key, reply)
    except Exception:
        pass
    return True



SMOKE_CALLBACKS = {"smoke_ok": "冒烟通过", "smoke_bad": "还不行",
                   "smoke_fail": "还不行"}


def handle_smoke_callback(record: dict) -> bool:
    """Instant zero-LLM feedback for smoke-test buttons: answer the
    callback with a toast naming the choice, edit the original
    message to show the selection and clear its buttons, then mark
    handled. General buttons still go to the agent; a smoke tap
    should never wait on agent latency to show feedback."""
    if record.get("kind") != "callback_query":
        return False
    label = SMOKE_CALLBACKS.get(record.get("callback_data") or "")
    if label is None:
        return False
    if OWNER_IDS and record.get("from_id") not in OWNER_IDS:
        return False
    key = record_key(record)
    try:
        tg.call("answerCallbackQuery",
                {"callback_query_id": record["callback_id"],
                 "text": "已选：%s ♡" % label}, _retries=0)
    except Exception:
        pass
    result = tg.call("editMessageText", {
        "chat_id": record["chat_id"],
        "message_id": record["message_id"],
        "text": "冒烟按钮已收到♡ 主人已选：%s，回调链路正常。" % label,
        "reply_markup": {"inline_keyboard": []}})
    try:
        tg.outbox_record("editMessageText(smoke)", record["chat_id"],
                         result, key, label)
    except Exception:
        pass
    try:
        lock_fh = open(os.path.join(BASE, "claim.lock"), "a+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        handled_path = os.path.join(BASE, "handled.txt")
        existing = set()
        try:
            existing = {l.strip() for l in open(handled_path) if l.strip()}
        except OSError:
            pass
        if key not in existing:
            with open(handled_path, "a", encoding="utf-8") as fh:
                fh.write(key + "\n"); fh.flush(); os.fsync(fh.fileno())
        fcntl.flock(lock_fh, fcntl.LOCK_UN); lock_fh.close()
    except OSError:
        pass
    return True


PROCESSING_CALLBACK = "__processing__"
PROCESSING_MARKUP = {"inline_keyboard": [[
    {"text": "⏳ 正在处理，请勿重复点",
     "callback_data": PROCESSING_CALLBACK}]]}


def _mark_handled(record: dict) -> None:
    """Append this record's key to handled.txt under the claim lock
    (zero-LLM handled paths: placeholder taps, duplicate taps,
    non-owner taps — none of these should wake an agent)."""
    key = record_key(record)
    try:
        lock_fh = open(os.path.join(BASE, "claim.lock"), "a+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        handled_path = os.path.join(BASE, "handled.txt")
        existing = set()
        try:
            existing = {l.strip() for l in open(handled_path) if l.strip()}
        except OSError:
            pass
        if key not in existing:
            with open(handled_path, "a", encoding="utf-8") as fh:
                fh.write(key + "\n"); fh.flush(); os.fsync(fh.fileno())
        fcntl.flock(lock_fh, fcntl.LOCK_UN); lock_fh.close()
    except OSError:
        pass


def _answer_callback(record: dict, text: str) -> None:
    record["_callback_acked"] = True
    try:
        tg.call("answerCallbackQuery",
                {"callback_query_id": record.get("callback_id"),
                 "text": text[:200]}, _retries=0)
    except Exception:
        pass


def _is_duplicate_tap(record: dict) -> bool:
    """Same button on the same message tapped again while the first
    tap is still unhandled (double-click before the ⏳ placeholder
    landed, or impatience while the agent works). Once the first is
    handled the same data may legitimately be reused, so handled
    earlier taps do not count."""
    try:
        handled = {l.strip() for l in
                   open(os.path.join(BASE, "handled.txt")) if l.strip()}
    except OSError:
        handled = set()
    try:
        with open(QUEUE, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return False
    for line in lines:
        try:
            other = json.loads(line)
        except Exception:
            continue
        if other.get("kind") != "callback_query":
            continue
        if other.get("callback_id") == record.get("callback_id"):
            continue
        if (other.get("chat_id") == record.get("chat_id")
                and other.get("message_id") == record.get("message_id")
                and other.get("callback_data")
                == record.get("callback_data")
                and record_key(other) not in handled):
            return True
    return False


def handle_callback_loading(record: dict) -> bool:
    """Instant ⏳ loading state for button taps (owner feedback
    2026-12-26: the toast flashes by, so a tap looked unregistered
    and invited repeat clicks). Correction same day: clients DO
    show a native progress indicator on the pressed button from
    the tap until answerCallbackQuery — bot code cannot customise
    that ripple/spinner, only control how long it lasts. So a
    normal tap is answered only AFTER the ⏳ placeholder edit:
    the native indicator covers click→placeholder with no gap,
    then the toast stops it. (Answering first, as before, killed
    the native effect almost instantly.)

    The moment a tap lands — before any agent wakes — the original
    message gains a persistent 「⏳ 已选：<label>，正在处理…」 line and
    every option button is replaced by one ⏳ placeholder. Tapping
    the placeholder (or re-tapping the same option while the first
    tap is unhandled, or a non-owner tapping in a group) only gets
    a toast and is marked handled here, never waking an agent or
    re-running the action. A normal owner tap returns False: the
    agent still processes it and edits the message to
    「✅ 已选：<label>，已处理」 with buttons cleared (❌ on failure),
    so the message never stays stuck on ⏳. Smoke callbacks are
    handled earlier and finish instantly, so they skip this."""
    if record.get("kind") != "callback_query":
        return False
    data = record.get("callback_data") or ""
    if data == PROCESSING_CALLBACK:
        _answer_callback(record, "⏳ 正在处理中，不用重复点哦")
        _mark_handled(record)
        return True
    if OWNER_IDS and record.get("from_id") not in OWNER_IDS:
        _answer_callback(record, "只有主人能点这个按钮哦")
        _mark_handled(record)
        return True
    if _is_duplicate_tap(record):
        _answer_callback(record, "⏳ 已收到，正在处理，不用重复点哦")
        _mark_handled(record)
        return True
    label = record.get("callback_label") or data or "已选"
    chat_id, message_id = record.get("chat_id"), record.get("message_id")
    if not chat_id or not message_id:
        _answer_callback(record, "已选：%s，处理中…" % label)
        return False
    suffix = "\n\n⏳ 已选：%s，正在处理…请勿重复点" % label
    original = record.get("text") or ""
    result = None
    if original:
        is_caption = bool(record.get("message_is_caption"))
        limit = 1024 if is_caption else 4096
        body = original
        if len(body) + len(suffix) > limit:
            body = body[:max(0, limit - len(suffix))]
        params = {"chat_id": chat_id, "message_id": message_id,
                  "reply_markup": PROCESSING_MARKUP}
        params["caption" if is_caption else "text"] = body + suffix
        # Keep original formatting when nothing was truncated;
        # appending at the end does not shift entity offsets.
        if record.get("message_entities") and body == original:
            params["caption_entities" if is_caption else "entities"] = \
                record["message_entities"]
        method = "editMessageCaption" if is_caption else "editMessageText"
        try:
            result = tg.call(method, params, _retries=0)
        except Exception:
            result = None
        if result is not None:
            try:
                tg.outbox_record(method + "(loading)", chat_id, result,
                                 record_key(record), body + suffix)
            except Exception:
                pass
    if not (result and result.get("ok")):
        # Media without a caption, or the text edit failed: at
        # least swap the buttons for the ⏳ placeholder so the
        # loading state is visible and options cannot be re-tapped.
        try:
            result = tg.call("editMessageReplyMarkup", {
                "chat_id": chat_id, "message_id": message_id,
                "reply_markup": PROCESSING_MARKUP}, _retries=0)
            tg.outbox_record("editMessageReplyMarkup(loading)", chat_id,
                             result, record_key(record), suffix.strip())
        except Exception:
            pass
    # Answer last: until here the client's native button progress
    # indicator has been showing since the tap, bridging the gap
    # to the ⏳ placeholder above.
    _answer_callback(record, "已选：%s，处理中…" % label)
    return False


def signal_download(record: dict) -> None:
    """Auto-download owner-sent media (learned from 沐沐/喵喵) in a
    detached worker; sidecar lands in inbox/<key>.json. Bot API
    download cap is 20MB, larger files stay file_id-only."""
    media = record.get("media") or {}
    if not media.get("file_id"):
        return
    if OWNER_IDS and record.get("from_id") not in OWNER_IDS:
        return
    if (media.get("file_size") or 0) > 20 * 1024 * 1024:
        return
    import subprocess
    name = media.get("file_name") or (
        "media." + {"photo": "jpg", "voice": "ogg", "video": "mp4",
                    "audio": "mp3", "animation": "mp4",
                    "sticker": "webp"}.get(media.get("type"), "bin"))
    try:
        subprocess.Popen(
            [sys.executable, os.path.join(BASE, "download_worker.py"),
             record_key(record), media["file_id"], name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, start_new_session=True,
            close_fds=True)
    except Exception:
        pass


def main() -> int:
    os.makedirs(BASE, exist_ok=True)
    # Only one getUpdates consumer at a time: the resident listener
    # holds watch.lock for its whole lifetime, so a direct fetch.py
    # run (manual backfill or debugging) must
    # stand down while the lock is held instead of racing the holder
    # with a second concurrent consumer — Telegram would 409 one of
    # them, and queue/offset writes could interleave. The handle stays
    # referenced for the whole run so GC cannot release the flock.
    lock_fh = open(os.path.join(BASE, "watch.lock"), "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("LOCKED")
        return 0
    offset = load_offset()
    result = tg.call("getUpdates", {
        "offset": offset,
        "timeout": 0,
        "limit": 100,
        "allowed_updates": tg.ALLOWED_UPDATES,
    }, http_timeout=30)
    if not result.get("ok"):
        print("ERROR " + str(result.get("description", result))[:200])
        return 1
    updates = result.get("result", [])
    relevant = []
    max_id = offset - 1
    with open(QUEUE, "a", encoding="utf-8") as qf:
        for update in updates:
            record = compact(update)
            max_id = max(max_id, int(update.get("update_id", 0)))
            if is_dropped(record):
                try:
                    with open(DROPPED, "a", encoding="utf-8") as df:
                        df.write(json.dumps(
                            record, ensure_ascii=False) + "\n")
                except Exception:
                    pass
                continue
            qf.write(json.dumps(record, ensure_ascii=False) + "\n")
            if is_relevant(record):
                if handle_direct(record):
                    continue
                if handle_smoke_callback(record):
                    continue
                if handle_callback_loading(record):
                    continue
                relevant.append(record)
                mark_read(record)
                signal_download(record)
                signal_typing(record)
                signal_watchdog(record)
    if updates:
        save_offset(max_id + 1)
    if not relevant:
        print("NONE")
        return 0
    print(f"RELEVANT {len(relevant)}")
    for r in relevant:
        line = {
            "chat_id": r["chat_id"], "chat_type": r["chat_type"],
            "chat_title": r["chat_title"], "thread_id": r["thread_id"],
            "from": r["from_username"] or r["from_name"],
            "from_is_bot": r["from_is_bot"],
            "message_id": r["message_id"], "kind": r["kind"],
            "key": record_key(r),
            "callback_data": r.get("callback_data"),
            "media": (r.get("media") or {}).get("type"),
            "media_group_id": r.get("media_group_id"),
            "text": (r["text"] or "")[:300],
        }
        print(json.dumps(line, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
