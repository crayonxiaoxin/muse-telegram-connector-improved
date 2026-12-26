# Local improvements over upstream

2026-12-26 button feedback round:

- Button taps get an instant ⏳ loading state in the listener
  (original message edited, options swapped for one placeholder,
  duplicate/placeholder/non-owner taps answered by toast and
  marked handled without waking the agent); the agent finishes by
  editing to ✅ 已选 and clearing buttons.
- Command menu expanded to 9 items (/ping /status /tasks /yangmao
  /checkin /photo /usage /stop /help); /ping /status /help are
  answered by the listener with zero LLM calls.

2026-12-25 group audit upgrade (seven Muse telegram bots compared):

- Sending: document/voice/audio/animation/sticker/video-note,
  media-group albums, location, poll, edit/delete/forward/copy/pin,
  inline buttons + callback answers, command menu.
- Long text auto-split (4000-char chunks), caption overflow follow-up,
  HTML/Markdown parse-error plain fallback, 429 retry_after,
  streaming multipart uploads, 50MB precheck.
- Outbox log (`outbox.jsonl`) + `--dedupe-key`: a retried agent turn
  cannot send the same reply twice.
- Inbound: callback_query, message_reaction, poll/poll_answer,
  channel posts; queue records keep media_group_id, entities,
  quote/reply text+media, forward origin, location/contact/poll.
- Hook wakes on pure-media, edited, callback and my_chat_member
  records (not just text messages); one shared record_key format.
- claim.py + maintain.py now live in the repo (no more drift);
  maintain archives handled records older than 30 days and trims logs.
- Group allowlist via local.json group_ids; owner-only reactions.
- Automated tests in tests/ (unittest, no network).

Earlier improvements: 5s hook wake, --parse-mode, media file_id
preservation + download-file, group/bot-interop setup,
set-profile-photo via Bot API.
