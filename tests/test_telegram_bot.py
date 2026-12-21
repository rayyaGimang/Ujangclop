"""Telegram bot messages: HTML formatting, emoji, escaping, limits, buttons and delivery flow.

Runs against the code directly with its own empty data folder. Nothing is sent to Telegram: the API call is replaced
with a small recorder."""
import html as html_lib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-tgbot-")
os.environ.update(DATABASE_URL="", PEAKCUT_ACCOUNTS="0", PEAKCUT_PUBLIC_URL="http://127.0.0.1:8765",
                  PEAKCUT_UPDATE_CHECK="0")
sys.path.insert(0, ".")
from studio import auth, config, ctx, db, jobs, telegram_bot as tb  # noqa: E402

db.init()
fails = []


def check(name, got, want=True):
    ok = want(got) if callable(want) else got == want
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f"   got {got!r}"))
    ok or fails.append(name)


TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9-]*)(?:\s[^<>]*)?>")


def balanced(markup: str) -> bool:
    stack = []
    for m in TAG.finditer(markup):
        closing, name = m.group(1), m.group(2).lower()
        if closing:
            if not stack or stack.pop() != name:
                return False
        elif not m.group(0).endswith("/>"):
            stack.append(name)
    return not stack and "<" not in TAG.sub("", markup)


def visible(markup: str) -> str:
    return html_lib.unescape(TAG.sub("", markup))


def visible_len(markup: str) -> int:
    return len(visible(markup))


USER, _ = auth._create("tg@example.com", "Tg", password_hash="x")
TOKEN = "123456:ABCDEFGHIJKLMNOPQRSTUVWX"
CHAT = "123456789"
PUBLIC = "https://peakcut.example.com"


# ---- helpers: escaping, cutting, progress bar, hashtags
check("HTML special characters are escaped", tb._esc("<b>A & B</b>"), "&lt;b&gt;A &amp; B&lt;/b&gt;")
check("plain text is cut before escaping with an ellipsis", tb._plain_cut("abcdefgh", 5), "abcd…")
check("plain text short enough stays as it is", tb._plain_cut("abc", 5), "abc")

cut = tb._html_cut("<b>ab&amp;cd</b>", 16)
check("HTML cut stays within the limit", len(cut) <= 16, True)
check("HTML cut keeps tags balanced", balanced(cut), True)
check("HTML cut keeps an entity whole", "&amp;" in cut and "&am…" not in cut, True)
cut2 = tb._html_cut("<b>Hello &amp; world</b>", 15)
check("HTML cut never leaves a broken entity or tag", balanced(cut2) and "&am…" not in cut2 and len(cut2) <= 15, True)
long_plain = "<b>" + "a" * 5000 + "</b>"
cut3 = tb._html_cut(long_plain, 3800)
check("a very long message is cut to the safe length", len(cut3) <= 3800 and balanced(cut3) and cut3.endswith("</b>"), True)
check("progress bar empty", tb._bar(0), "▱" * 10)
check("progress bar half", tb._bar(50), "▰" * 5 + "▱" * 5)
check("progress bar full", tb._bar(100), "▰" * 10)
check("progress bar clamps bad values", tb._bar("x"), "▱" * 10)

tags = tb._hashtags(["#Satu", "dua kata!", "satu", "tiga_3", "!!", "empat", "lima", "enam"])
check("hashtags are sanitized, unique and at most five", tags, ["Satu", "duakata", "tiga_3", "empat", "lima"])

# ---- public link and inline buttons
config.PUBLIC_URL = "http://127.0.0.1:8765"
check("no button for a localhost dashboard", tb._open_button(), None)
check("no phone link for a localhost dashboard", tb._public_link(), "")
config.PUBLIC_URL = "http://localhost:8765"
check("no button for localhost by name", tb._open_button(), None)
config.PUBLIC_URL = PUBLIC
button = tb._open_button()
markup = json.loads(button) if button else {}
check("button opens PeakCut on a public address",
      markup.get("inline_keyboard", [[{}]])[0][0].get("url"), PUBLIC + "/app/videos")
check("button has the dashboard label", markup.get("inline_keyboard", [[{}]])[0][0].get("text"), "🎞 Buka PeakCut")
check("details link is public only", tb._public_link(), PUBLIC + "/app/videos")

# ---- captions
clip = {"title": "Judul <seru> & \"mantap\"", "hook": "Hook lain", "description": "Deskripsi <b>tebal</b> & aman",
        "score": 87, "start": 10, "end": 52, "hashtags": ["#satu", "dua kata", "SATU", "tiga", "empat", "lima", "enam"]}
caption = tb._caption({}, clip)
check("caption starts with the clip emoji and bold title", caption.startswith("🎬 <b>Judul &lt;seru&gt; &amp; \"mantap\"</b>"), True)
check("caption score and duration line", "⭐ Skor 87/100 · ⏱ 0:42" in caption, True)
check("caption sanitized hashtags with max five", "🏷 #satu #duakata #tiga #empat #lima" in caption and "enam" not in caption, True)
check("caption is balanced HTML", balanced(caption), True)

huge = tb._caption({}, {"title": "<" * 4000 + "&" * 1000, "score": 99, "start": 0, "end": 60,
                        "hashtags": ["a", "b", "c", "d", "e", "f"]})
check("caption never exceeds the 950 safe limit (raw)", len(huge) <= tb.CAPTION_SAFE, True)
check("caption never exceeds the 950 safe limit (visible)", visible_len(huge) <= tb.CAPTION_SAFE, True)
check("long caption stays valid HTML", balanced(huge), True)
check("long caption does not leave an escaped character cut in half",
      not re.search(r"&[a-zA-Z0-9#]*…", huge) and not re.search(r"<[^>]*…", huge), True)

# ---- details after the video
details = tb._details(clip)
check("details heading", details.startswith("📝 <b>Detail klip</b>"), True)
check("details hook escaped and labelled", "💡 <b>Hook:</b> Hook lain" in details, True)
check("details duration line", "⏱ <b>Durasi:</b> 0:42 · mulai 0:10 di video" in details, True)
check("details description in a blockquote and escaped",
      "<blockquote>Deskripsi &lt;b&gt;tebal&lt;/b&gt; &amp; aman</blockquote>" in details, True)
check("details link uses public dashboard", f'<a href="{PUBLIC}/app/videos">Buka PeakCut</a>' in details, True)
check("details are balanced HTML", balanced(details), True)
check("details skipped when hook equals title and description is empty",
      tb._details({"title": "Sama", "hook": "sama", "description": "", "start": 0, "end": 30}), "")
check("details still sent when only a hook differs",
      "Hook lain" in tb._details({"title": "Judul", "hook": "Hook lain", "description": "", "start": 0, "end": 30}), True)
check("details still sent when description exists",
      "<blockquote>Ada</blockquote>" in tb._details({"title": "Sama", "hook": "Sama", "description": "Ada",
                                                    "start": 0, "end": 30}), True)

# ---- /status
active = {"id": "job-1", "status": "running", "progress": 0.5, "stage": "Transcribe <x>", "title": "Video <A & B>",
          "options": {"max_clips": 4}, "clips": [{"status": "done"}, {"status": "done"}, {"status": "error"}],
          "error": None}
done_job = {"id": "job-2", "status": "done", "progress": 1.0, "stage": "Done", "title": "Selesai",
            "options": {"max_clips": 2}, "clips": [{"status": "done"}, {"status": "done"}], "error": None}
cancel_job = {"id": "job-3", "status": "error", "progress": 0.2, "stage": "Cancelled", "title": "Dibatalkan",
              "options": {"max_clips": 3}, "clips": [], "error": jobs.CANCELLED}
fail_job = {"id": "job-4", "status": "error", "progress": 0.1, "stage": "Download", "title": "Rusak",
            "options": {"max_clips": 1}, "clips": [], "error": "boom <x>"}
with patch.object(jobs, "list_jobs", return_value=[active, done_job, cancel_job, fail_job]), \
        patch.object(jobs, "public", side_effect=lambda j: j):
    status = tb._status_text()
check("status heading", "📊 <b>Status PeakCut</b>" in status, True)
check("status active section", "⏳ <b>Sedang diproses</b>" in status, True)
check("status shows a progress bar and percent", "▰▰▰▰▰▱▱▱▱▱ 50%" in status, True)
check("status shows stage and escape it", "📝 Transcribe &lt;x&gt;" in status, True)
check("status shows clip target and failures", "🎯 Klip: 2/4 (1 gagal)" in status, True)
check("status escapes job title", "Video &lt;A &amp; B&gt;" in status and "Video <A & B>" not in status, True)
check("status has recent icons: done", "✅ selesai" in status, True)
check("status has recent icons: failed", "❌ gagal" in status, True)
check("status has recent icons: cancelled", "⏹ dibatalkan" in status, True)
check("status has balanced HTML", balanced(status), True)
check("status stays within the safe message length", len(status) <= tb.MESSAGE_SAFE, True)

# ---- command replies and settings
tb.save({"token": TOKEN, "chat_id": CHAT, "enabled": True, "mode": "video", "max_clips": 3,
         "min_len": 15, "max_len": 45, "transcript": "fast"})
calls = []


def capture_reply(*args, **kwargs):
    calls.append((args, kwargs))
    return True


with patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_status_text", return_value="STATUS"):
    tb._command("/help", ["/help"], TOKEN, CHAT)
    tb._command("/settings", ["/settings"], TOKEN, CHAT)
    tb._command("/status", ["/status"], TOKEN, CHAT)
help_text = calls[0][0][2]
settings_text = calls[1][0][2]
check("help uses title and emoji", "🎬 <b>PeakCut Bot</b>" in help_text and "🚀 <b>Buat klip</b>" in help_text, True)
check("help lists commands as code with escaped <link>", "<code>/clip &lt;link&gt; [jumlah]</code>" in help_text, True)
check("help lists status, settings and defaults",
      all(x in help_text for x in ("<code>/status</code>", "<code>/settings</code>", "<code>/jumlah 3</code>",
                                    "<code>/setrender cepat|penuh</code>")), True)
check("help is balanced HTML", balanced(help_text), True)
check("settings heading and active bot", "⚙️ <b>Setelan Telegram</b>" in settings_text and "🟢 Bot: <b>aktif</b>" in settings_text, True)
check("settings shows chat, mode, count, duration and transcript",
      all(x in settings_text for x in ("💬 Chat ID: <code>123456789</code>", "📤 Kirim sebagai: <b>video",
                                       "🎯 Jumlah klip: <b>3</b>", "⏱ Durasi: <b>15–45</b> detik",
                                       "📝 Transkripsi: <b>cepat (berhenti saat klip cukup)</b>")), True)
check("settings is balanced HTML", balanced(settings_text), True)
check("status command replies with the status text", calls[2][0][2], "STATUS")

# ---- /clip asks which part of the video first, and starts nothing yet
created = []
fake_job = {"id": "job-1", "title": "https://youtu.be/abc", "source": {"name": "https://youtu.be/abc"},
            "options": {"max_clips": 2}}
fake_info = {"title": "Video <A & B>", "uploader": "Kanal & Co", "duration": 3600.0, "is_live": False}


def create_recorder(source, options, enqueue=True, creator=None, kind="video"):
    created.append({"source": source, "options": dict(options)})
    return dict(fake_job, options=dict(options))


with patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing") as typing, \
        patch.object(tb.media, "site_allowed", return_value=True), patch.object(tb.tools, "missing", return_value=False), \
        patch.object(tb.loadmod, "disk_full", return_value=False), patch.object(tb.jobs, "busy_count", return_value=0), \
        patch.object(tb.brain, "require_ai", return_value=None), \
        patch.object(tb.media, "info", return_value=fake_info), \
        patch.object(tb.jobs, "create", side_effect=create_recorder), patch.object(tb.jobs, "save"), \
        patch.object(tb.jobs, "enqueue"):
    calls.clear()
    created.clear()
    tb._pending_drop(CHAT)
    tb._clip_command(["/clip", "https://youtu.be/abc", "2"], TOKEN, CHAT)
ask_text, ask_kw = calls[0][0][2], calls[0][1]
ask_markup = json.loads(ask_kw.get("reply_markup") or "{}")
ask_buttons = [b for row in ask_markup.get("inline_keyboard", []) for b in row]
check("clip card asks for the part of the video",
      "🆕 <b>Link diterima</b>" in ask_text and "✂️ <b>Bagian video</b>" in ask_text, True)
check("clip card shows title, channel and length escaped",
      all(x in ask_text for x in ("🎬 <b>Video &lt;A &amp; B&gt;</b>", "📺 Kanal &amp; Co", "⏱ Durasi: <b>1:00:00</b>",
                                    "🎯 Jumlah klip: <b>2</b>", "⏱ Durasi klip: <b>15–45</b> detik")), True)
check("clip card has whole video, pick minutes and cancel buttons",
      [b.get("text") for b in ask_buttons], ["⏱ Seluruh video", "✂️ Pilih menit", "❌ Batal"])
check("no job is created before confirmation", created, [])
check("typing hint is sent while reading the link", typing.call_args[0][2], "typing")
check("clip card is balanced HTML", balanced(ask_text), True)
ask_pend = tb._pending_get(CHAT)
check("pending confirmation saved with a nonce", bool(ask_pend and ask_pend.get("nonce")), True)
check("callback data stays within 64 bytes",
      all(len(b.get("callback_data", "")) <= 64 for b in ask_buttons), True)
nonce = ask_pend["nonce"]

check("live link shows live instead of a duration",
      "🔴 <b>Live</b>" in tb._ask_text({"title": "Live", "live": True, "duration": 0, "n": 1}), True)
check("unknown duration is said plainly",
      "tidak diketahui" in tb._ask_text({"title": "X", "duration": 0, "n": 1}), True)

config.PUBLIC_URL = "http://127.0.0.1:8765"
check("no button on localhost confirmation", tb._open_button(), None)
config.PUBLIC_URL = PUBLIC

# ---- part-of-video parsing
check("range in minutes", tb._parse_range("12-45", 3600), (720.0, 2700.0))
check("range with spaces around the dash", tb._parse_range("12 - 45", 3600), (720.0, 2700.0))
check("range separated by a space", tb._parse_range("12 45", 3600), (720.0, 2700.0))
check("range separated by a comma", tb._parse_range("12,45", 3600), (720.0, 2700.0))
check("decimal minutes", tb._parse_range("12.5-45", 3600), (750.0, 2700.0))
check("minutes:seconds", tb._parse_range("12:30-13:00", 3600), (750.0, 780.0))
check("hours:minutes:seconds", tb._parse_range("1:00:00-1:05:30", 7200), (3600.0, 3930.0))
check("range without a known duration skips the end check", tb._parse_range("0-999", 0), (0.0, 59940.0))


def bad_range(text, duration=3600):
    try:
        tb._parse_range(text, duration)
        return False
    except ValueError:
        return True


check("range with end before start is refused", bad_range("45-12"), True)
check("range shorter than 30 s is refused", bad_range("12-12") and bad_range("12:00-12:20"), True)
check("range past the end of the video is refused", bad_range("50-70"), True)
check("range starting past the video is refused", bad_range("70-80"), True)
check("nonsense range is refused", bad_range("abc") and bad_range("12") and bad_range("12-45-60"), True)
check("bad seconds in clock format are refused", bad_range("12:75-13:00") and bad_range("1:75:00-2:00:00"), True)

# ---- tapping the confirmation buttons
events = []


def cb_api(token, method, data=None, files=None, timeout=40):
    events.append((method, dict(data or {})))
    return True, {"ok": True}


def tap(action, n, msg_id=11, chat=CHAT):
    cq = {"id": "cb-1", "data": f"cf:{action}:{n}",
          "message": {"message_id": msg_id, "chat": {"id": int(chat)}, "date": int(time.time())}}
    tb._handle_callback(cq, {**tb.load(), "chat_id": CHAT, "owner": USER.id, "token": TOKEN})


events.clear()
with patch.object(tb, "_api", side_effect=cb_api):
    tap("pick", nonce)
methods = [m for m, _ in events]
check("pick answers the button tap", "answerCallbackQuery" in methods, True)
check("pick edits the card into the range prompt",
      any(m == "editMessageText" and "Pilih bagian video" in d.get("text", "") and "12-45" in d.get("text", "")
          and d.get("parse_mode") == "HTML" for m, d in events), True)
check("pick keeps a cancel button on the prompt",
      any(m == "editMessageText" and "Batal" in d.get("reply_markup", "") for m, d in events), True)
check("pending stage is now range", tb._pending_get(CHAT).get("stage"), "range")

with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._handle_message({"chat": {"id": int(CHAT)}, "text": "12-45"},
                       {**tb.load(), "chat_id": CHAT, "owner": USER.id})
rng_text, rng_kw = calls[0][0][2], calls[0][1]
rng_btns = [b for row in json.loads(rng_kw.get("reply_markup") or "{}").get("inline_keyboard", []) for b in row]
check("plain range text shows the chosen part for confirmation",
      "✅ <b>Bagian dipilih</b>" in rng_text and "✂️ Bagian: <b>12:00 – 45:00</b> (33:00)" in rng_text, True)
check("range confirmation shows count and asks to start",
      "🎯 Jumlah klip: <b>2</b>" in rng_text and "Proses sekarang?" in rng_text, True)
check("range confirmation has start, edit and cancel buttons",
      [b.get("text") for b in rng_btns], ["✅ Mulai", "✏️ Ubah", "❌ Batal"])
check("range confirmation is balanced HTML", balanced(rng_text), True)
check("pending keeps the range in seconds",
      (tb._pending_get(CHAT).get("start"), tb._pending_get(CHAT).get("end"), tb._pending_get(CHAT).get("stage")),
      (720.0, 2700.0, "confirm"))

with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._handle_message({"chat": {"id": int(CHAT)}, "text": "45-12"},
                       {**tb.load(), "chat_id": CHAT, "owner": USER.id})
check("invalid range is explained and keeps the pending link",
      "Akhir bagian harus setelah awalnya" in calls[0][0][2] and tb._pending_get(CHAT) is not None, True)

events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), \
        patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing"), \
        patch.object(tb.tools, "missing", return_value=False), patch.object(tb.loadmod, "disk_full", return_value=False), \
        patch.object(tb.jobs, "busy_count", return_value=0), patch.object(tb.brain, "require_ai", return_value=None), \
        patch.object(tb.jobs, "create", side_effect=create_recorder), patch.object(tb.jobs, "save"), \
        patch.object(tb.jobs, "enqueue") as enq2, patch.object(tb, "_find_full_transcript", return_value=None):
    calls.clear()
    tap("go", nonce)
check("start tap answers and edits the card",
      any(m == "answerCallbackQuery" for m, _ in events)
      and any(m == "editMessageText" and "Diproses" in d.get("text", "") for m, d in events), True)
start_text = calls[-1][0][2] if calls else ""
check("job is created with the chosen range and count",
      bool(created) and created[0]["options"].get("range_start") == 720.0
      and created[0]["options"].get("range_end") == 2700.0
      and created[0]["options"].get("max_clips") == 2, True)
check("start reply shows the part of the video",
      "✅ <b>Diterima!</b>" in start_text and "✂️ Bagian: <b>12:00 – 45:00</b>" in start_text
      and "🎬 <b>https://youtu.be/abc</b>" in start_text, True)
check("start reply has the dashboard button on a public address",
      "inline_keyboard" in str(calls[-1][1].get("reply_markup", "")), True)
check("used confirmation is dropped", tb._pending_get(CHAT), None)
check("job is queued", enq2.call_count, 1)

events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), patch.object(tb, "_reply", side_effect=capture_reply), \
        patch.object(tb.jobs, "create", side_effect=create_recorder), patch.object(tb.jobs, "save"), \
        patch.object(tb.jobs, "enqueue"):
    calls.clear()
    tap("go", nonce)
check("a second tap cannot start a second job", created, [])
check("a used confirmation answers as expired",
      any(m == "answerCallbackQuery" and "kedaluwarsa" in str(d.get("text", "")) for m, d in events), True)
check("expired card tells the owner to send /clip again",
      any(m == "editMessageText" and "kedaluwarsa" in d.get("text", "") and "Kirim" in d.get("text", "")
          for m, d in events), True)

# ---- cancel, whole video, /rentang and /batal
with patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing"), \
        patch.object(tb.media, "site_allowed", return_value=True), patch.object(tb.tools, "missing", return_value=False), \
        patch.object(tb.loadmod, "disk_full", return_value=False), patch.object(tb.jobs, "busy_count", return_value=0), \
        patch.object(tb.brain, "require_ai", return_value=None), patch.object(tb.media, "info", return_value=fake_info):
    calls.clear()
    tb._pending_drop(CHAT)
    tb._clip_command(["/clip", "https://youtu.be/abc", "2"], TOKEN, CHAT)
nonce2 = tb._pending_get(CHAT)["nonce"]
events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), patch.object(tb.jobs, "create", side_effect=create_recorder):
    tap("cancel", nonce2)
check("cancel drops the pending link and starts nothing",
      created == [] and tb._pending_get(CHAT) is None, True)
check("cancel edits the card to say nothing was made",
      any(m == "editMessageText" and "Tidak ada job yang dibuat" in d.get("text", "") for m, d in events), True)

with patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing"), \
        patch.object(tb.media, "site_allowed", return_value=True), patch.object(tb.tools, "missing", return_value=False), \
        patch.object(tb.loadmod, "disk_full", return_value=False), patch.object(tb.jobs, "busy_count", return_value=0), \
        patch.object(tb.brain, "require_ai", return_value=None), patch.object(tb.media, "info", return_value=fake_info):
    calls.clear()
    tb._clip_command(["/clip", "https://youtu.be/abc", "2"], TOKEN, CHAT)
nonce3 = tb._pending_get(CHAT)["nonce"]
events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), \
        patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing"), \
        patch.object(tb.tools, "missing", return_value=False), patch.object(tb.loadmod, "disk_full", return_value=False), \
        patch.object(tb.jobs, "busy_count", return_value=0), patch.object(tb.brain, "require_ai", return_value=None), \
        patch.object(tb.jobs, "create", side_effect=create_recorder), patch.object(tb.jobs, "save"), \
        patch.object(tb.jobs, "enqueue"), patch.object(tb, "_find_full_transcript", return_value=None):
    calls.clear()
    tap("all", nonce3)
whole_text = calls[-1][0][2] if calls else ""
check("whole-video button starts a job without a range",
      bool(created) and "range_start" not in created[0]["options"]
      and "range_end" not in created[0]["options"], True)
check("whole-video reply has no part line and mentions the length",
      "✅ <b>Diterima!</b>" in whole_text and "Bagian:" not in whole_text
      and "⏱ Durasi: <b>15–45</b> detik" in whole_text, True)
check("whole-video confirmation is dropped", tb._pending_get(CHAT), None)

with patch.object(tb, "_reply", side_effect=capture_reply), patch.object(tb, "_typing"), \
        patch.object(tb.media, "site_allowed", return_value=True), patch.object(tb.tools, "missing", return_value=False), \
        patch.object(tb.loadmod, "disk_full", return_value=False), patch.object(tb.jobs, "busy_count", return_value=0), \
        patch.object(tb.brain, "require_ai", return_value=None), patch.object(tb.media, "info", return_value=fake_info):
    calls.clear()
    tb._clip_command(["/clip", "https://youtu.be/abc", "2"], TOKEN, CHAT)
nonce4 = tb._pending_get(CHAT)["nonce"]
events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), patch.object(tb.jobs, "create", side_effect=create_recorder):
    tap("edit", nonce4)
check("edit returns to the range prompt", tb._pending_get(CHAT).get("stage"), "range")

with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._command("/rentang", ["/rentang", "12", "45"], TOKEN, CHAT)
check("/rentang accepts minutes with a space",
      "✂️ Bagian: <b>12:00 – 45:00</b>" in calls[0][0][2], True)

with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._handle_message({"chat": {"id": int(CHAT)}, "text": "semua"},
                       {**tb.load(), "chat_id": CHAT, "owner": USER.id})
check("typing semua picks the whole video",
      "✂️ Bagian: <b>Seluruh video</b>" in calls[0][0][2]
      and tb._pending_get(CHAT).get("start") is None, True)

with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._command("/batal", ["/batal"], TOKEN, CHAT)
check("/batal cancels the waiting link",
      "Dibatalkan" in calls[0][0][2] and tb._pending_get(CHAT) is None, True)
with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._command("/batal", ["/batal"], TOKEN, CHAT)
check("/batal with nothing waiting says so", "Tidak ada konfirmasi" in calls[0][0][2], True)
with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._command("/rentang", ["/rentang", "12", "45"], TOKEN, CHAT)
check("/rentang without a waiting link explains it",
      "Belum ada link yang menunggu" in calls[0][0][2], True)

# ---- expired pending and callbacks from another chat
tb._patch_state(pending={CHAT: {**ask_pend, "ts": time.time() - tb.PENDING_TTL - 5}})
check("a pending link older than the TTL is dropped", tb._pending_get(CHAT), None)
events.clear()
created.clear()
with patch.object(tb, "_api", side_effect=cb_api), patch.object(tb.jobs, "create", side_effect=create_recorder):
    tap("all", "abcdef", chat="999")
check("callback from another chat is ignored and only answered",
      created == [] and [m for m, _ in events], ["answerCallbackQuery"])
check("help mentions the confirmation and cancel commands",
      "Pilih dulu bagian videonya" in tb.HELP and "<code>/batal</code>" in tb.HELP, True)

# ---- summary messages
job_done = {"options": {"max_clips": 3}, "stopped_early": True,
            "clips": [{"status": "done", "telegram": {"sent": True}},
                      {"status": "done", "telegram": {"sent": False}},
                      {"status": "error"}]}
p_done = {"status": "done", "title": "Judul <A & B>", "source": {}, "clips": job_done["clips"]}
summary = tb._summary_text(job_done, p_done)
check("done summary heading, title and count",
      "✅ <b>Selesai!</b>" in summary and "🎬 <b>Judul &lt;A &amp; B&gt;</b>" in summary and "📦 2/3 klip berhasil dibuat" in summary, True)
check("done summary warns about failed sends", "⚠️ 1 klip gagal dikirim — file disimpan 24 jam" in summary, True)
check("done summary mentions early stop", "⚡ Transkripsi dihentikan lebih awal (mode cepat)." in summary, True)
check("done summary is balanced HTML", balanced(summary), True)
summary_cancel = tb._summary_text({"options": {"max_clips": 2}},
                                  {"status": "error", "error": jobs.CANCELLED, "stage": "Cancelled",
                                   "title": "Dibatalkan", "clips": []})
check("cancelled summary", "⏹ <b>Dibatalkan</b>" in summary_cancel and "🎬 <b>Dibatalkan</b>" in summary_cancel, True)
summary_fail = tb._summary_text({"options": {"max_clips": 2}},
                                {"status": "error", "error": "Rusak <x> & y", "stage": "Download",
                                 "title": "Video", "clips": []})
check("failed summary", "❌ <b>Gagal memproses</b>" in summary_fail and "❗ Rusak &lt;x&gt; &amp; y" in summary_fail, True)
check("failed summary balanced HTML", balanced(summary_fail), True)

# ---- _reply, _typing and _send_file talk to Telegram in HTML mode
api_calls = []


def record_api(token, method, data=None, files=None, timeout=40):
    api_calls.append((token, method, data, files))
    if method == "sendVideo":
        return True, {"message_id": 7}
    return True, {"ok": True}


with patch.object(tb, "_api", side_effect=record_api):
    ok = tb._reply(TOKEN, CHAT, 'Halo <x> & y', reply_markup={"inline_keyboard": []})
check("_reply reports success", ok, True)
check("_reply sends parse_mode HTML", api_calls[-1][2].get("parse_mode"), "HTML")
check("_reply passes reply markup as JSON", json.loads(api_calls[-1][2]["reply_markup"]), {"inline_keyboard": []})
check("_reply escapes nothing itself but keeps HTML markup", api_calls[-1][2]["text"], 'Halo <x> & y')

with patch.object(tb, "_api", side_effect=record_api):
    tb._reply(TOKEN, CHAT, "<b>" + "z" * 5000 + "</b>")
big = api_calls[-1][2]["text"]
check("_reply cuts oversized messages safely", len(big) <= tb.MESSAGE_SAFE and balanced(big), True)

with patch.object(tb, "_api", side_effect=record_api):
    tb._typing(TOKEN, CHAT)
check("_typing sends a chat action", api_calls[-1][1], "sendChatAction")
check("_typing defaults to typing", api_calls[-1][2]["action"], "typing")

clip_dir = Path(tempfile.mkdtemp(prefix="pc-tgsend-"))
clip_file = clip_dir / "clip.mp4"
clip_file.write_bytes(b"0" * 2048)
with patch.object(tb, "_api", side_effect=record_api):
    res = tb._send_file(TOKEN, CHAT, clip_file, "video", caption)
check("_send_file returns Telegram's result", res[0], True)
send_data = api_calls[-1][2]
check("video upload uses sendVideo", api_calls[-1][1], "sendVideo")
check("video upload is HTML with streaming", send_data.get("parse_mode") == "HTML" and send_data.get("supports_streaming") == "true", True)
check("video caption stays within the safe limit", len(send_data["caption"]) <= tb.CAPTION_SAFE and balanced(send_data["caption"]), True)
with patch.object(tb, "_api", side_effect=record_api):
    tb._send_file(TOKEN, CHAT, clip_file, "document", caption)
check("document upload uses sendDocument with HTML", api_calls[-1][1] == "sendDocument" and api_calls[-1][2].get("parse_mode") == "HTML", True)
shutil.rmtree(clip_dir, ignore_errors=True)

# ---- failed clip message
fail_dir = Path(tempfile.mkdtemp(prefix="pc-tgfail-"))
(fail_dir / "clips").mkdir()
(fail_dir / "clips" / "clip.mp4").write_bytes(b"x" * (1024 * 1024))
fail_job = {"id": "job-9", "dir": str(fail_dir), "clips": []}
fail_clip = {"id": "clip-1", "title": "Judul <x>", "file": "clip.mp4"}
with patch.object(tb.jobs, "save"), patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._fail_clip(fail_job, fail_clip, TOKEN, CHAT, "video", f"boom {TOKEN} <x> & y")
fail_text, fail_kw = calls[0][0][2], calls[0][1]
fail_markup = json.loads(fail_kw.get("reply_markup") or "{}")
check("failed clip heading", "⚠️ <b>Klip gagal dikirim</b>" in fail_text, True)
check("failed clip title escaped", "🎬 Judul &lt;x&gt;" in fail_text, True)
check("failed clip shows file size", "📦 Ukuran: 1.0 MB" in fail_text, True)
check("failed clip hides the bot token", TOKEN not in fail_text and "boom *** &lt;x&gt; &amp; y" in fail_text, True)
check("failed clip explains 24 hour keep and has a link",
      "🗂 File disimpan 24 jam di PeakCut." in fail_text and f'href="{PUBLIC}/app/videos"' in fail_text, True)
check("failed clip has the dashboard button",
      fail_markup.get("inline_keyboard", [[{}]])[0][0].get("url"), PUBLIC + "/app/videos")
check("failed clip message balanced HTML", balanced(fail_text), True)
check("failed clip marked not sent", fail_clip["telegram"]["sent"], False)
shutil.rmtree(fail_dir, ignore_errors=True)

# ---- delivery: typing, HTML caption, file removed, details after video
deliver_dir = Path(tempfile.mkdtemp(prefix="pc-tgdeliver-"))
(deliver_dir / "clips").mkdir()
(deliver_dir / "clips" / "clip.mp4").write_bytes(b"x" * 64)
deliver_job = {"id": "job-d", "dir": str(deliver_dir), "user": USER.id, "options": {"max_clips": 2},
               "source": {"url": "https://youtu.be/abc"}}
deliver_clip = {"id": "c1", "status": "done", "file": "clip.mp4", "title": "Judul <A & B>", "hook": "Judul <A & B>",
                "description": "Deskripsi <x> & y", "score": 80, "start": 0, "end": 30, "hashtags": ["satu"]}
deliver_job["clips"] = [deliver_clip]
d_calls = []
with patch.object(tb, "_api", side_effect=record_api), patch.object(tb.jobs, "get", return_value=deliver_job), \
        patch.object(tb.jobs, "save"), patch.object(tb, "_typing") as d_typing, \
        patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    api_calls.clear()
    tb._deliver(USER.id, "job-d", "c1")
check("delivery marks the clip sent", deliver_clip.get("telegram", {}).get("sent"), True)
check("delivery removes the sent clip file", not (deliver_dir / "clips" / "clip.mp4").exists(), True)
check("delivery sends upload_video typing first", d_typing.call_args[0][2], "upload_video")
check("delivery uploads as HTML video with safe caption",
      api_calls[-1][1] == "sendVideo" and api_calls[-1][2].get("parse_mode") == "HTML"
      and balanced(api_calls[-1][2]["caption"]) and len(api_calls[-1][2]["caption"]) <= tb.CAPTION_SAFE, True)
check("delivery sends escaped details after the video",
      calls and calls[-1][0][2].startswith("📝 <b>Detail klip</b>")
      and "<blockquote>Deskripsi &lt;x&gt; &amp; y</blockquote>" in calls[-1][0][2]
      and balanced(calls[-1][0][2]), True)
shutil.rmtree(deliver_dir, ignore_errors=True)

# ---- authorization and /start chat id
with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._handle_message({"chat": {"id": 999}, "text": "/status"}, {**tb.load(), "chat_id": CHAT})
check("messages from another chat are ignored", calls, [])
with patch.object(tb, "_reply", side_effect=capture_reply):
    calls.clear()
    tb._handle_message({"chat": {"id": 777}, "text": "/start"}, {"token": TOKEN, "chat_id": "", "owner": ""})
check("first /start answers with the chat id",
      calls and "Chat ID kamu: <code>777</code>" in calls[0][0][2], True)

print("ALL PASSED" if not fails else f"{len(fails)} failed")
db.engine.dispose()
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
