import os, sys, tempfile, unittest
os.environ.setdefault("TG_RELAY_DIR", tempfile.mkdtemp())
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "connector", "bin"))
sys.path.insert(0, os.path.join(ROOT, "relay"))
import tg, fetch  # noqa: E402


class Args: pass


class TestTg(unittest.TestCase):
    def test_split_text(self):
        chunks = tg.split_text("段落。\n\n" * 2000)
        self.assertTrue(all(len(c) <= 4000 for c in chunks))
        self.assertGreater(len(chunks), 1)

    def test_strip_markup(self):
        self.assertEqual(tg.strip_markup("<b>a</b> &amp; b"), "a & b")

    def test_buttons(self):
        a = Args(); a.button = ["好|yes"]; a.button_row = ["一|1;二|2"]
        a.url_button = ["打开|https://example.com"]
        kb = tg.parse_buttons(a)["inline_keyboard"]
        self.assertEqual(kb[0][0]["callback_data"], "yes")
        self.assertEqual(len(kb[1]), 2)
        self.assertIn("url", kb[2][0])

    def test_multipart_streaming_length(self):
        with tempfile.NamedTemporaryFile(delete=False) as fh:
            fh.write(b"x" * 100000); path = fh.name
        body = tg._MultipartBody({"chat_id": "1"}, {"document": path})
        data = b""
        while True:
            chunk = body.read(8192)
            if not chunk:
                break
            data += chunk
        self.assertEqual(len(data), body.length)
        self.assertIn(b"x" * 1000, data)
        os.unlink(path)

    def test_send_text_dedupe_and_split(self):
        calls = []
        orig = tg.call
        tg.call = lambda m, p, **k: calls.append(p) or {
            "ok": True, "result": {"message_id": len(calls)}}
        try:
            r = tg.send_text(1, "好" * 9000, dedupe_key="test-key-1")
            self.assertTrue(r["ok"]); self.assertEqual(r["chunks"], 3)
            n = len(calls)
            r2 = tg.send_text(1, "好" * 9000, dedupe_key="test-key-1")
            self.assertTrue(r2.get("deduped")); self.assertEqual(len(calls), n)
        finally:
            tg.call = orig


class TestFetch(unittest.TestCase):
    def test_compact_photo_album_quote(self):
        rec = fetch.compact({"update_id": 9, "message": {
            "message_id": 5, "date": 1, "media_group_id": "g1",
            "chat": {"id": -1, "type": "group", "title": "t"},
            "from": {"id": 7, "first_name": "A"},
            "photo": [{"file_id": "small", "file_size": 1},
                      {"file_id": "big", "file_size": 99}],
            "caption": "看图",
            "quote": {"text": "引用"},
            "reply_to_message": {"message_id": 4, "text": "原文",
                                 "from": {"id": 8, "username": "b"}},
            "forward_origin": {"type": "user"},
            "location": {"latitude": 1.0, "longitude": 2.0}}})
        self.assertEqual(rec["media"]["file_id"], "big")
        self.assertEqual(rec["media_group_id"], "g1")
        self.assertEqual(rec["reply_to_text"], "原文")
        self.assertEqual(rec["quote_text"], "引用")
        self.assertEqual(fetch.record_key(rec), "-1:5")

    def test_compact_callback(self):
        rec = fetch.compact({"update_id": 10, "callback_query": {
            "id": "cb1", "data": "yes", "from": {"id": 7},
            "message": {"message_id": 6, "date": 1, "text": "选?",
                        "chat": {"id": 7, "type": "private"}}}})
        self.assertEqual(rec["callback_data"], "yes")
        self.assertEqual(fetch.record_key(rec), "7:callback:cb1")
        self.assertTrue(fetch.is_relevant(rec))

    def test_compact_edited_and_reaction(self):
        rec = fetch.compact({"update_id": 11, "edited_message": {
            "message_id": 5, "edit_date": 99, "text": "改",
            "chat": {"id": 7, "type": "private"}, "from": {"id": 7}}})
        self.assertEqual(fetch.record_key(rec), "7:5:edit:99")
        rec = fetch.compact({"update_id": 12, "message_reaction": {
            "message_id": 5, "date": 1, "user": {"id": 7},
            "chat": {"id": 7, "type": "private"},
            "new_reaction": [{"type": "emoji", "emoji": "❤️"}]}})
        self.assertEqual(rec["new_reaction"][0]["emoji"], "❤️")


if __name__ == "__main__":
    unittest.main()


class TestRound2(unittest.TestCase):
    def test_direct_command_owner_only(self):
        fetch.OWNER_IDS = {7}
        rec = {"kind": "message", "chat_type": "private",
               "from_id": 7, "text": "/ping"}
        self.assertIn("pong", fetch.direct_command(rec))
        rec["from_id"] = 8
        self.assertIsNone(fetch.direct_command(rec))
        rec = {"kind": "message", "chat_type": "group",
               "from_id": 7, "text": "/ping"}
        self.assertIsNone(fetch.direct_command(rec))

    def test_claim_unique_keys(self):
        import claim
        self.assertEqual(claim.unique_keys(["a", "b", "a"]), ["a", "b"])


class TestCallbackClicker(unittest.TestCase):
    def test_clicker_is_callback_from_not_message_author(self):
        # 梦梦's bug: button message author is the bot itself; the
        # clicker must come from callback_query.from.
        rec = fetch.compact({"update_id": 20, "callback_query": {
            "id": "cb9", "data": "smoke_ok", "from": {"id": 7},
            "message": {"message_id": 6, "date": 1, "text": "选?",
                        "from": {"id": 999, "is_bot": True},
                        "chat": {"id": 7, "type": "private"}}}})
        self.assertEqual(rec["from_id"], 7)
        self.assertFalse(rec["from_is_bot"])


class TestSmokeCallback(unittest.TestCase):
    def test_smoke_callback_instant_feedback(self):
        fetch.OWNER_IDS = {7}
        calls = []
        orig = fetch.tg.call
        fetch.tg.call = lambda m, p, **k: calls.append((m, p)) or {"ok": True}
        try:
            rec = {"kind": "callback_query", "callback_id": "cb1",
                   "callback_data": "smoke_ok", "from_id": 7,
                   "chat_id": 7, "message_id": 6}
            self.assertTrue(fetch.handle_smoke_callback(rec))
            methods = [c[0] for c in calls]
            self.assertEqual(methods, ["answerCallbackQuery",
                                       "editMessageText"])
            self.assertIn("冒烟通过", calls[0][1]["text"])
            self.assertEqual(
                calls[1][1]["reply_markup"], {"inline_keyboard": []})
            rec["callback_data"] = "real_choice"
            self.assertFalse(fetch.handle_smoke_callback(rec))
        finally:
            fetch.tg.call = orig


class TestCallbackLoading(unittest.TestCase):
    def setUp(self):
        fetch.OWNER_IDS = {7}
        self.calls = []
        self.orig = fetch.tg.call
        fetch.tg.call = lambda m, p, **k: \
            self.calls.append((m, p)) or {"ok": True}
        for name in ("queue.jsonl", "handled.txt"):
            path = os.path.join(fetch.BASE, name)
            if os.path.exists(path):
                os.unlink(path)

    def tearDown(self):
        fetch.tg.call = self.orig

    def _rec(self, **kw):
        rec = {"kind": "callback_query", "callback_id": "cb1",
               "callback_data": "opt1", "callback_label": "好呀",
               "from_id": 7, "chat_id": 7, "message_id": 6,
               "text": "选一个?", "message_is_caption": False}
        rec.update(kw)
        return rec

    def test_compact_callback_label_and_caption(self):
        rec = fetch.compact({"update_id": 30, "callback_query": {
            "id": "cb9", "data": "opt1", "from": {"id": 7},
            "message": {"message_id": 6, "date": 1, "caption": "看图选",
                        "chat": {"id": 7, "type": "private"},
                        "reply_markup": {"inline_keyboard": [[
                            {"text": "好呀", "callback_data": "opt1"},
                            {"text": "不要", "callback_data": "opt2"}]]}}}})
        self.assertEqual(rec["callback_label"], "好呀")
        self.assertTrue(rec["message_is_caption"])

    def test_owner_tap_gets_loading_placeholder(self):
        # Returns False: agent still processes and edits to ✅.
        self.assertFalse(fetch.handle_callback_loading(self._rec()))
        methods = [c[0] for c in self.calls]
        # Edit first, answer last: the client's native button
        # progress indicator runs from tap until answerCallbackQuery,
        # so answering after the edit bridges click→⏳ with no gap.
        self.assertEqual(methods, ["editMessageText",
                                   "answerCallbackQuery"])
        self.assertIn("已选：好呀", self.calls[1][1]["text"])
        edited = self.calls[0][1]
        self.assertIn("⏳ 已选：好呀，正在处理", edited["text"])
        btn = edited["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(btn["callback_data"], "__processing__")
        self.assertIn("⏳", btn["text"])

    def test_placeholder_tap_only_toasts_and_is_handled(self):
        rec = self._rec(callback_data="__processing__",
                        callback_label="⏳ 正在处理，请勿重复点")
        self.assertTrue(fetch.handle_callback_loading(rec))
        self.assertEqual([c[0] for c in self.calls],
                         ["answerCallbackQuery"])
        self.assertIn("不用重复点", self.calls[0][1]["text"])
        handled = open(os.path.join(fetch.BASE, "handled.txt")).read()
        self.assertIn("7:callback:cb1", handled)

    def test_duplicate_tap_while_unhandled_suppressed(self):
        import json as _json
        with open(os.path.join(fetch.BASE, "queue.jsonl"), "w") as fh:
            fh.write(_json.dumps(self._rec(callback_id="cb0")) + "\n")
        self.assertTrue(fetch.handle_callback_loading(self._rec()))
        self.assertEqual([c[0] for c in self.calls],
                         ["answerCallbackQuery"])
        self.assertIn("不用重复点", self.calls[0][1]["text"])

    def test_non_owner_tap_does_not_lock_buttons(self):
        self.assertTrue(fetch.handle_callback_loading(
            self._rec(from_id=8)))
        self.assertEqual([c[0] for c in self.calls],
                         ["answerCallbackQuery"])
        self.assertIn("只有主人", self.calls[0][1]["text"])
