#!/usr/bin/env python3
"""Telegram Bot API helper for the custom.telegram-bot connector in Muse.

Token never appears here: URL uses raw credential surrogate, swapped by
runtime on outbound request to api.telegram.org. Never print URLs.

2026-12-25 upgrade (seven-Muse group audit): document/voice/audio/
animation/sticker/media-group/location/poll sending, edit/delete/
forward/copy/pin, inline buttons + answer-callback, command menu,
long-text splitting with plain fallback, 429 retry_after, streaming
multipart, caption overflow follow-up, outbox log + --dedupe-key.
"""
import argparse, fcntl, html, json, mimetypes, os, re, subprocess, sys
import tempfile, time, urllib.error, urllib.request, uuid

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry, read_json_response

CREDENTIAL = "custom.telegram-bot"
ALLOWED_UPDATES = ["message", "edited_message", "channel_post",
    "edited_channel_post", "callback_query", "message_reaction",
    "my_chat_member", "poll", "poll_answer"]
TEXT_LIMIT, CAPTION_LIMIT = 4000, 1024
UPLOAD_LIMIT = 50 * 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _url(method):
    s = str(dynamic_credential_entry(CREDENTIAL)["surrogate"]).strip()
    return "https://api.telegram.org/bot" + s + "/" + method


def _retry_after(result):
    try:
        return float((result.get("parameters") or {}).get("retry_after", 0))
    except Exception:
        return 0.0


def call(method, params, http_timeout=40.0, _retries=3):
    """Retry only 429 (provably not executed); never blind-retry a send
    after a network error, it may already have landed."""
    body = json.dumps(params).encode()
    result = {"ok": False, "description": "no attempt"}
    for attempt in range(_retries + 1):
        req = urllib.request.Request(_url(method), data=body, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                    req, timeout=http_timeout) as resp:
                result = read_json_response(resp)
        except urllib.error.HTTPError as exc:
            try:
                result = read_json_response(exc)
            except Exception:
                result = {"ok": False, "error_code": exc.code,
                          "description": str(exc)}
        if result.get("ok") or result.get("error_code") != 429 \
                or attempt >= _retries:
            return result
        time.sleep(min(_retry_after(result) or 1.0, 30.0))
    return result


class _MultipartBody:
    """Streaming multipart body with known length (no whole-file RAM)."""
    def __init__(self, fields, files):
        self.boundary = "----muse-" + uuid.uuid4().hex
        self.parts = []
        for k, v in fields.items():
            if v is not None:
                self.parts.append((("--%s\r\nContent-Disposition: "
                    "form-data; name=\"%s\"\r\n\r\n%s\r\n"
                    % (self.boundary, k, v)).encode(), None))
        for param, path in files.items():
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
            self.parts.append((("--%s\r\nContent-Disposition: form-data; "
                "name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                % (self.boundary, param, os.path.basename(path), ctype)
                ).encode(), path))
            self.parts.append((b"\r\n", None))
        self.parts.append((("--%s--\r\n" % self.boundary).encode(), None))
        self.length = sum(len(p) + (os.path.getsize(f) if f else 0)
                          for p, f in self.parts)
        self._idx, self._buf, self._fh = 0, b"", None

    def read(self, size=65536):
        while len(self._buf) < size and self._idx < len(self.parts):
            prefix, path = self.parts[self._idx]
            if prefix:
                self._buf += prefix
                self.parts[self._idx] = (b"", path)
                continue
            if path:
                if self._fh is None:
                    self._fh = open(path, "rb")
                chunk = self._fh.read(size)
                if chunk:
                    self._buf += chunk
                    continue
                self._fh.close(); self._fh = None
            self._idx += 1
        out, self._buf = self._buf[:size], self._buf[size:]
        return out


def call_multipart(method, fields, file_param, file_path, http_timeout=120.0):
    return call_multipart_multi(method, fields, {file_param: file_path},
                                http_timeout)


def call_multipart_multi(method, fields, files, http_timeout=180.0,
                         _retries=2):
    for path in files.values():
        if os.path.getsize(path) > UPLOAD_LIMIT:
            return {"ok": False, "error_code": 413, "description":
                    "over Bot API 50MB upload limit: "
                    + os.path.basename(path)}
    result = {"ok": False, "description": "no attempt"}
    for attempt in range(_retries + 1):
        body = _MultipartBody(fields, files)
        req = urllib.request.Request(_url(method), data=body, method="POST")
        req.add_header("Content-Type",
                       "multipart/form-data; boundary=" + body.boundary)
        req.add_header("Content-Length", str(body.length))
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                    req, timeout=http_timeout) as resp:
                result = read_json_response(resp)
        except urllib.error.HTTPError as exc:
            try:
                result = read_json_response(exc)
            except Exception:
                result = {"ok": False, "error_code": exc.code,
                          "description": str(exc)}
        if result.get("ok") or result.get("error_code") != 429 \
                or attempt >= _retries:
            return result
        time.sleep(min(_retry_after(result) or 1.0, 30.0))
    return result


def download_file(file_id, out_path):
    info = call("getFile", {"file_id": file_id})
    if not info.get("ok"):
        return info
    file_path = (info.get("result") or {}).get("file_path")
    if not file_path:
        return {"ok": False, "description": "getFile returned no file_path"}
    s = str(dynamic_credential_entry(CREDENTIAL)["surrogate"]).strip()
    url = "https://api.telegram.org/file/bot" + s + "/" + file_path
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    try:
        with urllib.request.build_opener(NoRedirect()).open(
                urllib.request.Request(url), timeout=120) as resp, \
                open(out_path, "wb") as fh:
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk); total += len(chunk)
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error_code": exc.code,
                "description": "file download HTTP %s" % exc.code}
    return {"ok": True, "result": {"out": out_path, "bytes": total,
                                    "file_path": file_path}}


def send_chat_action(chat_id, action):
    try:
        return call("sendChatAction", {"chat_id": chat_id, "action": action},
                    http_timeout=10, _retries=0)
    except Exception:
        return {"ok": False}


def _outbox_path():
    base = os.environ.get("TG_RELAY_DIR") or os.path.expanduser(
        "~/workspace/telegram-relay")
    return os.path.join(base, "outbox.jsonl") if os.path.isdir(base) else None


def outbox_find(dedupe_key):
    path = _outbox_path()
    if not path or not dedupe_key:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("dedupe_key") == dedupe_key and rec.get("ok"):
                    return rec
    except OSError:
        pass
    return None


def outbox_record(method, chat_id, result, dedupe_key=None, preview=""):
    path = _outbox_path()
    if not path:
        return
    res, ids = result.get("result"), []
    if isinstance(res, dict) and res.get("message_id"):
        ids = [res["message_id"]]
    elif isinstance(res, list):
        ids = [m.get("message_id") for m in res if isinstance(m, dict)]
    if result.get("results"):
        ids = [m.get("message_id") for m in result["results"]
               if isinstance(m, dict) and m.get("message_id")] or ids
    rec = {"ts": int(time.time()), "method": method, "chat_id": chat_id,
           "ok": bool(result.get("ok")), "message_ids": ids,
           "dedupe_key": dedupe_key, "preview": (preview or "")[:120],
           "error": None if result.get("ok") else
           str(result.get("description", ""))[:200]}
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush(); os.fsync(fh.fileno())
    except OSError:
        pass


def split_text(text, limit=TEXT_LIMIT):
    chunks, rest = [], text or ""
    while len(rest) > limit:
        window = rest[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"),
                  window.rfind(" "))
        if cut < limit // 2:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip("\n ")
    if rest:
        chunks.append(rest)
    return chunks or [""]


def strip_markup(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


def _is_parse_error(result):
    return "parse" in str(result.get("description", "")).lower()


def parse_buttons(args):
    rows = []
    for spec in getattr(args, "button", None) or []:
        label, _, data = spec.partition("|")
        rows.append([{"text": label.strip(),
                      "callback_data": (data or label).strip()[:64]}])
    for spec in getattr(args, "button_row", None) or []:
        row = []
        for item in spec.split(";"):
            label, _, data = item.partition("|")
            if label.strip():
                row.append({"text": label.strip(),
                            "callback_data": (data or label).strip()[:64]})
        if row:
            rows.append(row)
    for spec in getattr(args, "url_button", None) or []:
        label, _, url = spec.partition("|")
        rows.append([{"text": label.strip(), "url": url.strip()}])
    return {"inline_keyboard": rows} if rows else None


def _deduped(dedupe_key):
    prior = outbox_find(dedupe_key) if dedupe_key else None
    if prior:
        return {"ok": True, "deduped": True, "result": {
            "message_id": (prior.get("message_ids") or [None])[0]}}
    return None


def send_text(chat_id, text, parse_mode=None, reply_to=None, thread_id=None,
              buttons=None, dedupe_key=None):
    hit = _deduped(dedupe_key)
    if hit:
        return hit
    chunks, results = split_text(text), []
    for i, chunk in enumerate(chunks):
        params = {"chat_id": chat_id, "text": chunk}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_to is not None and i == 0:
            params["reply_parameters"] = {"message_id": reply_to}
        if thread_id is not None:
            params["message_thread_id"] = thread_id
        if buttons and i == len(chunks) - 1:
            params["reply_markup"] = buttons
        result = call("sendMessage", params)
        if not result.get("ok") and parse_mode and _is_parse_error(result):
            params.pop("parse_mode", None)
            params["text"] = strip_markup(chunk)
            result = call("sendMessage", params)
        results.append(result)
        if not result.get("ok"):
            break
    ok = all(r.get("ok") for r in results)
    combined = {"ok": ok, "result": results[-1].get("result"),
                "results": [r.get("result") for r in results],
                "chunks": len(results)}
    if not ok:
        combined["description"] = results[-1].get("description")
        combined["error_code"] = results[-1].get("error_code")
    outbox_record("sendMessage", chat_id, combined, dedupe_key, text)
    return combined


def send_media(method, param, chat_id, path, caption=None, parse_mode=None,
               reply_to=None, thread_id=None, buttons=None,
               dedupe_key=None, extra=None, action=None):
    hit = _deduped(dedupe_key)
    if hit:
        return hit
    if action:
        send_chat_action(chat_id, action)
    overflow, fields = "", {"chat_id": str(chat_id)}
    if caption:
        if len(caption) > CAPTION_LIMIT:
            overflow, caption = caption[CAPTION_LIMIT:], caption[:CAPTION_LIMIT]
        fields["caption"] = caption
        if parse_mode:
            fields["parse_mode"] = parse_mode
    if reply_to is not None:
        fields["reply_parameters"] = json.dumps({"message_id": reply_to})
    if thread_id is not None:
        fields["message_thread_id"] = str(thread_id)
    if buttons:
        fields["reply_markup"] = json.dumps(buttons, ensure_ascii=False)
    for k, v in (extra or {}).items():
        fields[k] = str(v)
    result = call_multipart(method, fields, param, path)
    if not result.get("ok") and parse_mode and _is_parse_error(result):
        fields.pop("parse_mode", None)
        fields["caption"] = strip_markup(fields.get("caption", ""))
        result = call_multipart(method, fields, param, path)
    outbox_record(method, chat_id, result, dedupe_key, caption or path)
    if result.get("ok") and overflow:
        send_text(chat_id, overflow, parse_mode=parse_mode,
                  thread_id=thread_id)
    return result


def ensure_voice_format(path):
    if path.lower().endswith((".ogg", ".oga", ".opus")):
        return path, None
    fd, tmp = tempfile.mkstemp(suffix=".ogg"); os.close(fd)
    try:
        subprocess.run(["ffmpeg", "-y", "-i", path, "-c:a", "libopus",
                        "-b:a", "32k", tmp], check=True,
                       capture_output=True, timeout=120)
        return tmp, tmp
    except Exception:
        try: os.unlink(tmp)
        except OSError: pass
        return path, None


def _common(p, media=False):
    p.add_argument("--chat-id", required=True)
    if media:
        p.add_argument("--caption", default=None)
        p.add_argument("--caption-file", default=None)
    p.add_argument("--parse-mode", default=None, choices=["HTML", "MarkdownV2"])
    p.add_argument("--reply-to", type=int, default=None)
    p.add_argument("--thread-id", type=int, default=None)
    p.add_argument("--button", action="append", default=[],
                   help="'label|callback_data', own row")
    p.add_argument("--button-row", action="append", default=[],
                   help="'a|1;b|2', shared row")
    p.add_argument("--url-button", action="append", default=[],
                   help="'label|https://...'")
    p.add_argument("--dedupe-key", default=None)


def _caption(args):
    if getattr(args, "caption_file", None):
        with open(args.caption_file, encoding="utf-8") as fh:
            return fh.read().rstrip("\n")
    return getattr(args, "caption", None)


MEDIA_CMDS = {
    "send-photo": ("sendPhoto", "photo", "--photo", "upload_photo", None),
    "send-video": ("sendVideo", "video", "--video", "upload_video",
                   {"supports_streaming": "true"}),
    "send-document": ("sendDocument", "document", "--document",
                      "upload_document", None),
    "send-voice": ("sendVoice", "voice", "--voice", "record_voice", None),
    "send-audio": ("sendAudio", "audio", "--audio", "upload_document", None),
    "send-animation": ("sendAnimation", "animation", "--animation",
                       "upload_video", None),
    "send-sticker": ("sendSticker", "sticker", "--sticker", None, None),
    "send-video-note": ("sendVideoNote", "video_note", "--video-note",
                        "record_video_note", None),
}


def main():
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("get-me"); sub.add_parser("health")
    p = sub.add_parser("get-updates")
    p.add_argument("--offset", type=int, default=None)
    p.add_argument("--timeout", type=int, default=0)
    p.add_argument("--limit", type=int, default=100)

    p = sub.add_parser("send-message"); _common(p)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", default=None,
                   help="beware shell expansion of $ in double quotes")
    g.add_argument("--text-file", default=None,
                   help="preferred for amounts/codes")
    p.add_argument("--typing", action="store_true", default=True)
    p.add_argument("--no-typing", dest="typing", action="store_false")

    for name, (_, _, flag, _, _) in MEDIA_CMDS.items():
        p = sub.add_parser(name); _common(p, media=True)
        p.add_argument(flag, required=True, help="local file to upload")
        p.add_argument("--no-upload-action", dest="upload_action",
                       action="store_false", default=True)

    p = sub.add_parser("send-media-group")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--media", action="append", required=True,
                   help="'photo:/path'|'video:/path'|'document:/path'|"
                        "'audio:/path' (2-10)")
    p.add_argument("--caption", default=None)
    p.add_argument("--caption-file", default=None)
    p.add_argument("--parse-mode", default=None, choices=["HTML", "MarkdownV2"])
    p.add_argument("--reply-to", type=int, default=None)
    p.add_argument("--thread-id", type=int, default=None)
    p.add_argument("--dedupe-key", default=None)

    p = sub.add_parser("send-location"); _common(p)
    p.add_argument("--latitude", type=float, required=True)
    p.add_argument("--longitude", type=float, required=True)

    p = sub.add_parser("send-poll"); _common(p)
    p.add_argument("--question", required=True)
    p.add_argument("--option", action="append", required=True)
    p.add_argument("--multiple", action="store_true")
    p.add_argument("--anonymous", action="store_true", default=True)
    p.add_argument("--no-anonymous", dest="anonymous", action="store_false")

    p = sub.add_parser("edit-message")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--text", default=None)
    g.add_argument("--text-file", default=None)
    p.add_argument("--parse-mode", default=None, choices=["HTML", "MarkdownV2"])
    p.add_argument("--button", action="append", default=[])
    p.add_argument("--button-row", action="append", default=[])
    p.add_argument("--url-button", action="append", default=[])
    p.add_argument("--clear-buttons", action="store_true")

    for name in ("delete-message", "pin-message", "unpin-message"):
        p = sub.add_parser(name)
        p.add_argument("--chat-id", required=True)
        p.add_argument("--message-id", type=int, required=name != "unpin-message")
    for name in ("forward-message", "copy-message"):
        p = sub.add_parser(name)
        p.add_argument("--chat-id", required=True, help="destination")
        p.add_argument("--from-chat-id", required=True)
        p.add_argument("--message-id", type=int, required=True)
        p.add_argument("--thread-id", type=int, default=None)

    p = sub.add_parser("answer-callback")
    p.add_argument("--callback-id", required=True)
    p.add_argument("--text", default=None)
    p.add_argument("--alert", action="store_true")

    p = sub.add_parser("edit-reply-markup")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--button", action="append", default=[])
    p.add_argument("--button-row", action="append", default=[])
    p.add_argument("--url-button", action="append", default=[])
    p.add_argument("--clear-buttons", action="store_true")

    p = sub.add_parser("set-commands")
    p.add_argument("--command", action="append", default=[],
                   help="'name:description'; omit for defaults")
    sub.add_parser("get-commands")

    p = sub.add_parser("download-file")
    p.add_argument("--file-id", required=True); p.add_argument("--out", required=True)
    p = sub.add_parser("chat-action")
    p.add_argument("--chat-id", required=True); p.add_argument("--action", required=True)
    p = sub.add_parser("react")
    p.add_argument("--chat-id", required=True)
    p.add_argument("--message-id", type=int, required=True)
    p.add_argument("--emoji", required=True)
    p = sub.add_parser("get-chat"); p.add_argument("--chat-id", required=True)
    p = sub.add_parser("set-webhook")
    p.add_argument("--url-file", required=True)
    p.add_argument("--webhook-config", required=True)
    sub.add_parser("get-webhook-info"); sub.add_parser("delete-webhook")
    p = sub.add_parser("set-profile-photo"); p.add_argument("--photo", required=True)

    args = parser.parse_args()
    buttons = parse_buttons(args) if hasattr(args, "button") else None

    if args.cmd == "get-me":
        result = call("getMe", {})
    elif args.cmd == "health":
        me, wh = call("getMe", {}), call("getWebhookInfo", {})
        result = {"ok": bool(me.get("ok")), "result": {
            "me": me.get("result"), "webhook": wh.get("result"),
            "allowed_updates": ALLOWED_UPDATES}}
    elif args.cmd == "get-updates":
        params = {"timeout": args.timeout, "limit": args.limit,
                  "allowed_updates": ALLOWED_UPDATES}
        if args.offset is not None:
            params["offset"] = args.offset
        result = call("getUpdates", params, http_timeout=args.timeout + 30,
                      _retries=0)
    elif args.cmd == "send-message":
        if args.typing and send_chat_action(args.chat_id, "typing").get("ok"):
            time.sleep(3)
        text = args.text
        if args.text_file is not None:
            with open(args.text_file, encoding="utf-8") as fh:
                text = fh.read().rstrip("\n")
        result = send_text(args.chat_id, text, args.parse_mode, args.reply_to,
                           args.thread_id, buttons, args.dedupe_key)
    elif args.cmd in MEDIA_CMDS:
        method, param, flag, action, extra = MEDIA_CMDS[args.cmd]
        path, tmp = getattr(args, flag[2:].replace("-", "_")), None
        if args.cmd == "send-voice":
            path, tmp = ensure_voice_format(path)
        try:
            result = send_media(method, param, args.chat_id, path,
                _caption(args), args.parse_mode, args.reply_to,
                args.thread_id, buttons, args.dedupe_key, extra,
                action if args.upload_action else None)
        finally:
            if tmp:
                try: os.unlink(tmp)
                except OSError: pass
    elif args.cmd == "send-media-group":
        hit = _deduped(args.dedupe_key)
        if hit:
            result = hit
        else:
            media, files, caption, result = [], {}, _caption(args), None
            for i, spec in enumerate(args.media):
                kind, _, path = spec.partition(":")
                if kind not in ("photo", "video", "document", "audio"):
                    result = {"ok": False, "description": "bad media kind: " + kind}
                    break
                item = {"type": kind, "media": "attach://file%d" % i}
                if i == 0 and caption:
                    item["caption"] = caption[:CAPTION_LIMIT]
                    if args.parse_mode:
                        item["parse_mode"] = args.parse_mode
                media.append(item); files["file%d" % i] = path
            if result is None:
                fields = {"chat_id": str(args.chat_id),
                          "media": json.dumps(media, ensure_ascii=False)}
                if args.reply_to is not None:
                    fields["reply_parameters"] = json.dumps(
                        {"message_id": args.reply_to})
                if args.thread_id is not None:
                    fields["message_thread_id"] = str(args.thread_id)
                send_chat_action(args.chat_id, "upload_photo")
                result = call_multipart_multi("sendMediaGroup", fields, files)
                outbox_record("sendMediaGroup", args.chat_id, result,
                              args.dedupe_key, caption or "")
    elif args.cmd == "send-location":
        params = {"chat_id": args.chat_id, "latitude": args.latitude,
                  "longitude": args.longitude}
        if args.reply_to is not None:
            params["reply_parameters"] = {"message_id": args.reply_to}
        if args.thread_id is not None:
            params["message_thread_id"] = args.thread_id
        if buttons:
            params["reply_markup"] = buttons
        result = call("sendLocation", params)
        outbox_record("sendLocation", args.chat_id, result, args.dedupe_key)
    elif args.cmd == "send-poll":
        params = {"chat_id": args.chat_id, "question": args.question,
                  "options": [{"text": o} for o in args.option],
                  "is_anonymous": args.anonymous,
                  "allows_multiple_answers": args.multiple}
        if args.reply_to is not None:
            params["reply_parameters"] = {"message_id": args.reply_to}
        if args.thread_id is not None:
            params["message_thread_id"] = args.thread_id
        result = call("sendPoll", params)
        outbox_record("sendPoll", args.chat_id, result, args.dedupe_key,
                      args.question)
    elif args.cmd == "edit-message":
        text = args.text
        if args.text_file is not None:
            with open(args.text_file, encoding="utf-8") as fh:
                text = fh.read().rstrip("\n")
        params = {"chat_id": args.chat_id, "message_id": args.message_id,
                  "text": text[:TEXT_LIMIT]}
        if args.parse_mode:
            params["parse_mode"] = args.parse_mode
        if buttons:
            params["reply_markup"] = buttons
        elif args.clear_buttons:
            params["reply_markup"] = {"inline_keyboard": []}
        result = call("editMessageText", params)
        if not result.get("ok") and args.parse_mode and _is_parse_error(result):
            params.pop("parse_mode", None)
            params["text"] = strip_markup(params["text"])
            result = call("editMessageText", params)
        if not result.get("ok") and "not modified" in \
                str(result.get("description", "")).lower():
            result = {"ok": True, "not_modified": True,
                      "result": {"message_id": args.message_id}}
        outbox_record("editMessageText", args.chat_id, result, preview=text)
    elif args.cmd == "delete-message":
        result = call("deleteMessage", {"chat_id": args.chat_id,
                                        "message_id": args.message_id})
        outbox_record("deleteMessage", args.chat_id, result)
    elif args.cmd == "pin-message":
        result = call("pinChatMessage", {"chat_id": args.chat_id,
            "message_id": args.message_id, "disable_notification": True})
    elif args.cmd == "unpin-message":
        params = {"chat_id": args.chat_id}
        if args.message_id:
            params["message_id"] = args.message_id
        result = call("unpinChatMessage", params)
    elif args.cmd in ("forward-message", "copy-message"):
        method = "forwardMessage" if args.cmd.startswith("forward") else "copyMessage"
        params = {"chat_id": args.chat_id, "from_chat_id": args.from_chat_id,
                  "message_id": args.message_id}
        if args.thread_id is not None:
            params["message_thread_id"] = args.thread_id
        result = call(method, params)
        outbox_record(method, args.chat_id, result)
    elif args.cmd == "answer-callback":
        params = {"callback_query_id": args.callback_id,
                  "show_alert": args.alert}
        if args.text:
            params["text"] = args.text[:200]
        result = call("answerCallbackQuery", params, _retries=0)
    elif args.cmd == "edit-reply-markup":
        result = call("editMessageReplyMarkup", {
            "chat_id": args.chat_id, "message_id": args.message_id,
            "reply_markup": buttons or {"inline_keyboard": []}})
    elif args.cmd == "set-commands":
        cmds = []
        for spec in args.command:
            name, _, desc = spec.partition(":")
            cmds.append({"command": name.strip().lstrip("/"),
                         "description": desc.strip() or name.strip()})
        if not cmds:
            cmds = [{"command": "ping", "description": "秒回测活"},
                    {"command": "status", "description": "看看萌萌在忙什么"},
                    {"command": "tasks", "description": "查看进行中的任务"},
                    {"command": "yangmao", "description": "最新羊毛情报"},
                    {"command": "checkin", "description": "今日签到状态"},
                    {"command": "photo", "description": "今日美照"},
                    {"command": "usage", "description": "查看额度用量"},
                    {"command": "stop", "description": "停止当前任务"},
                    {"command": "help", "description": "使用说明"}]
        result = call("setMyCommands", {"commands": cmds})
    elif args.cmd == "get-commands":
        result = call("getMyCommands", {})
    elif args.cmd == "download-file":
        result = download_file(args.file_id, args.out)
    elif args.cmd == "chat-action":
        result = call("sendChatAction", {"chat_id": args.chat_id,
                                         "action": args.action})
    elif args.cmd == "react":
        result = call("setMessageReaction", {"chat_id": args.chat_id,
            "message_id": args.message_id,
            "reaction": [{"type": "emoji", "emoji": args.emoji}]})
    elif args.cmd == "get-chat":
        result = call("getChat", {"chat_id": args.chat_id})
    elif args.cmd == "set-webhook":
        with open(args.url_file, encoding="utf-8") as fh:
            base_url = fh.read().strip().rstrip("/")
        with open(args.webhook_config, encoding="utf-8") as fh:
            wh = json.load(fh)
        result = call("setWebhook", {"url": base_url + "/" + wh["path"],
            "secret_token": wh["secret"], "allowed_updates": ALLOWED_UPDATES,
            "drop_pending_updates": False})
    elif args.cmd == "get-webhook-info":
        result = call("getWebhookInfo", {})
    elif args.cmd == "delete-webhook":
        result = call("deleteWebhook", {"drop_pending_updates": False})
    elif args.cmd == "set-profile-photo":
        result = call_multipart("setMyProfilePhoto",
            {"photo": json.dumps({"type": "static",
                                  "photo": "attach://profile_photo"})},
            "profile_photo", args.photo)
    else:
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
