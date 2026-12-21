"""Telegram bot: clip from chat, send finished clips, remove local files once delivered.

The bot talks to Telegram with long polling (getUpdates), so it only needs outbound HTTPS: no domain, no webhook, no
open port. One bot serves the whole PeakCut instance; the account that saves it in Settings owns the jobs it makes.
"""
import html
import json
import queue
import re
import secrets
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

import httpx

from . import auth, brain, censor, config, ctx, db, jobs, load as loadmod, media, tools

CFG = config.DATA_DIR / "telegram.json"
STATE = config.DATA_DIR / "telegram_state.json"
API = "https://api.telegram.org/bot{token}/{method}"

DEFAULTS = {"enabled": False, "token": "", "chat_id": "", "mode": "video",
            "min_len": 15, "max_len": 60, "max_clips": 6, "transcript": "fast", "owner": ""}
LIMITS = {"min_len": (5, 120), "max_len": (10, 180), "max_clips": (1, 20)}
FAIL_KEEP = 24 * 3600          # a clip that could not be sent stays on disk for a day
PENDING_TTL = 30 * 60          # a link waiting for its part of the video to be confirmed
CAPTION_MAX = 1024
CAPTION_SAFE = 950             # leave room under Telegram's 1024 caption limit
MESSAGE_SAFE = 3800            # leave room under Telegram's 4096 message limit
MAX_UPLOAD = 50 * 1024 * 1024  # the largest file a bot may send through Telegram's own servers

_lock = threading.RLock()
_started = False
_poll_thread = None
_poll_token = ""
_stop = threading.Event()
_deliver_q: "queue.Queue" = queue.Queue()
_pending: dict = {}            # job id -> deliveries still queued or uploading
_queued: set = set()           # (job id, clip id) already in the delivery queue
_pending_cv = threading.Condition()


def _enqueue(uid: str, jid: str, cid: str) -> bool:
    """Put a clip in the delivery queue once; True when this call added it."""
    key = (jid, cid)
    with _pending_cv:
        if key in _queued:
            return False
        _queued.add(key)
        _pending[jid] = _pending.get(jid, 0) + 1
    _deliver_q.put((uid, jid, cid))
    return True


def _finish(jid: str, cid: str) -> None:
    """A queued clip has been tried (sent, failed, or skipped for now)."""
    with _pending_cv:
        _queued.discard((jid, cid))
        n = _pending.get(jid, 0) - 1
        if n > 0:
            _pending[jid] = n
        else:
            _pending.pop(jid, None)
        _pending_cv.notify_all()


def _wait_pending(jid: str, timeout: float = 3600) -> None:
    """Wait until this job's queued clips have all been tried, so the summary arrives last."""
    end = time.time() + timeout
    with _pending_cv:
        while _pending.get(jid, 0) > 0:
            left = end - time.time()
            if left <= 0:
                return
            _pending_cv.wait(min(left, 5.0))


# ------------------------------------------------------------------ config and state
def _read(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, type(default)) else default
    except (OSError, ValueError):
        return default


def _write(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(data, indent=1)
    with _lock:
        for attempt in range(5):
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(path)      # on Windows a reader (antivirus, backup) can hold the old file for a moment
                return
            except PermissionError:
                if attempt == 4:
                    path.write_text(text, encoding="utf-8")
                else:
                    time.sleep(0.05)


def load() -> dict:
    with _lock:
        raw = _read(CFG, {})
    c = {**DEFAULTS, **(raw if isinstance(raw, dict) else {})}
    for k in LIMITS:
        try:
            c[k] = int(c[k])
        except (TypeError, ValueError):
            c[k] = DEFAULTS[k]
    if c["mode"] not in ("video", "document"):
        c["mode"] = DEFAULTS["mode"]
    if c["transcript"] not in ("fast", "full"):
        c["transcript"] = DEFAULTS["transcript"]
    return c


def save(patch: dict, uid: str = "") -> dict:
    """Change settings from the dashboard or a bot command. Raises ValueError with a readable reason."""
    with _lock:
        c = load()
        patch = patch if isinstance(patch, dict) else {}
        for k, v in patch.items():
            if k == "token":
                v = str(v or "").strip()
                if v:
                    if any(ch.isspace() for ch in v) or ":" not in v or len(v) < 20:
                        raise ValueError("That doesn't look like a Telegram bot token.")
                    c["token"] = v
                continue
            if k == "clear_token":
                if v:
                    c["token"] = ""
                continue
            if k == "enabled":
                c["enabled"] = bool(v)
                continue
            if k == "chat_id":
                v = str(v or "").strip()
                if v and not re.fullmatch(r"-?\d{3,}", v):
                    raise ValueError("Chat ID must be a number, like 123456789 or -1001234567890.")
                c["chat_id"] = v
                continue
            if k == "mode":
                if v not in ("video", "document"):
                    raise ValueError("Choose video or document.")
                c["mode"] = v
                continue
            if k == "transcript":
                v = {"cepat": "fast", "penuh": "full"}.get(str(v).lower(), str(v).lower())
                if v not in ("fast", "full"):
                    raise ValueError("Choose cepat or penuh.")
                c["transcript"] = v
                continue
            if k in LIMITS:
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    raise ValueError(f"{k} must be a whole number.")
                lo, hi = LIMITS[k]
                if not lo <= n <= hi:
                    raise ValueError(f"{k} must be between {lo} and {hi}.")
                c[k] = n
                continue
            if k == "owner":
                c["owner"] = str(v or "")
                continue
        if c["min_len"] >= c["max_len"]:
            raise ValueError(f"The shortest clip ({c['min_len']}s) must be shorter than the longest ({c['max_len']}s).")
        if c["enabled"] and not c["token"]:
            raise ValueError("Save a bot token before turning the bot on.")
        if uid:
            c["owner"] = uid
        _write(CFG, {k: c[k] for k in DEFAULTS})
        return c


def _state() -> dict:
    return _read(STATE, {})


def _patch_state(**kw) -> None:
    with _lock:
        st = _state()
        st.update(kw)
        _write(STATE, st)


# A link is not processed the moment it arrives: the owner first says which part of the video to clip. That
# choice waits in the state file, so a restart in between does not lose it.
def _pending_all() -> dict:
    p = _state().get("pending")
    return p if isinstance(p, dict) else {}


def _pending_get(chat_id) -> dict | None:
    """The confirmation waiting in this chat, or None. One older than the TTL is dropped on sight."""
    chat_id = str(chat_id)
    pend = _pending_all().get(chat_id)
    if not isinstance(pend, dict):
        return None
    try:
        age = time.time() - float(pend.get("ts") or 0)
    except (TypeError, ValueError):
        age = PENDING_TTL + 1
    if age > PENDING_TTL:
        _pending_drop(chat_id)
        return None
    return pend


def _pending_put(chat_id, pend: dict) -> dict:
    """Remember a link waiting for confirmation, keeping other chats' fresh ones."""
    chat_id = str(chat_id)
    now = time.time()
    keep = {}
    for k, v in _pending_all().items():
        if str(k) == chat_id or not isinstance(v, dict):
            continue
        try:
            if now - float(v.get("ts") or 0) <= PENDING_TTL:
                keep[str(k)] = v
        except (TypeError, ValueError):
            continue
    pend = {**pend, "ts": now}
    keep[chat_id] = pend
    _patch_state(pending=keep)
    return pend


def _pending_drop(chat_id) -> None:
    allp = _pending_all()
    if str(chat_id) in allp:
        allp.pop(str(chat_id), None)
        _patch_state(pending=allp)


def running() -> bool:
    return bool(_poll_thread and _poll_thread.is_alive() and not _stop.is_set())


def public() -> dict:
    c, st = load(), _state()
    return {"enabled": c["enabled"], "token_set": bool(c["token"]), "chat_id": c["chat_id"],
            "mode": c["mode"], "min_len": c["min_len"], "max_len": c["max_len"], "max_clips": c["max_clips"],
            "transcript": c["transcript"], "running": running(), "username": st.get("username", ""),
            "last_error": st.get("last_error", ""), "last_ok": st.get("last_ok", 0)}


# ------------------------------------------------------------------ talking to Telegram
def _api(token: str, method: str, data=None, files=None, timeout: float = 40):
    try:
        r = httpx.post(API.format(token=token, method=method), data=data, files=files, timeout=timeout)
    except httpx.TimeoutException:
        return False, "Telegram did not answer in time."
    except Exception:  # noqa: BLE001 - never put the URL (and the token) in an error message
        return False, "Could not connect to Telegram."
    try:
        j = r.json()
    except ValueError:
        return False, f"Telegram answered with an error ({r.status_code})."
    if not j.get("ok"):
        desc = str(j.get("description") or f"HTTP {r.status_code}")
        return False, desc.replace(token, "***")[:300]
    return True, j.get("result")


# ------------------------------------------------------------------ message formatting
_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^<>]*?)?\s*/?>")
_ENTITY_RE = re.compile(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")


def _esc(v) -> str:
    """Plain text for an HTML message: markup characters become entities."""
    return html.escape("" if v is None else str(v), quote=False)


def _attr(v) -> str:
    """Text inside an HTML attribute (quotes escaped too)."""
    return html.escape("" if v is None else str(v), quote=True)


def _plain_cut(text, limit: int) -> str:
    """Shorten plain text before escaping so it fits a line or field."""
    s = "" if text is None else str(text)
    limit = max(1, int(limit))
    if len(s) <= limit:
        return s
    return s[:limit - 1].rstrip() + "…"


def _html_cut(text, limit: int) -> str:
    """Keep a Telegram HTML string within `limit` characters, whole tags and entities, closing open tags."""
    text = "" if text is None else str(text)
    limit = max(1, int(limit))
    if len(text) <= limit:
        return text
    tokens = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "<":
            m = _TAG_RE.match(text, i)
            if m:
                raw = m.group(0)
                nm = re.match(r"</?\s*([a-zA-Z0-9-]+)", raw)
                tokens.append(("tag", raw, (nm.group(1).lower() if nm else ""), raw.startswith("</")))
                i = m.end()
                continue
        if text[i] == "&":
            m = _ENTITY_RE.match(text, i)
            if m:
                tokens.append(("entity", m.group(0), "", False))
                i = m.end()
                continue
        tokens.append(("char", text[i], "", False))
        i += 1

    def close_len(stack: list) -> int:
        return sum(len(name) + 3 for name in stack)

    out, stack, raw_len = [], [], 0
    truncated = False
    for kind, token, name, closing in tokens:
        if kind == "tag":
            if closing:
                if name not in stack:
                    continue
                idx = len(stack) - 1 - stack[::-1].index(name)
                closing_out = "".join(f"</{t}>" for t in reversed(stack[idx:]))
                new_stack = stack[:idx]
                need = len(closing_out) + 1 + close_len(new_stack)
                if raw_len + need > limit:
                    truncated = True
                    break
                out.append(closing_out)
                raw_len += len(closing_out)
                stack = new_stack
                continue
            new_stack = stack if token.rstrip().endswith("/>") else stack + [name]
            need = len(token) + 1 + close_len(new_stack)
            if raw_len + need > limit:
                truncated = True
                break
            out.append(token)
            raw_len += len(token)
            stack = new_stack
            continue
        need = len(token) + 1 + close_len(stack)
        if raw_len + need > limit:
            truncated = True
            break
        out.append(token)
        raw_len += len(token)
    if truncated:
        out.append("…")
    for name in reversed(stack):
        out.append(f"</{name}>")
    return "".join(out)


def _bar(pct, width: int = 10) -> str:
    try:
        p = max(0.0, min(100.0, float(pct or 0)))
    except (TypeError, ValueError):
        p = 0.0
    filled = max(0, min(width, int(round(p * width / 100.0))))
    return "▰" * filled + "▱" * (width - filled)


def _typing(token: str, chat_id, action: str = "typing") -> None:
    """Best-effort 'typing…' / 'uploading…' hint; a failure must never stop the action."""
    try:
        _api(token, "sendChatAction", data={"chat_id": str(chat_id), "action": action}, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def _public_link() -> str:
    """Dashboard link usable from a phone; empty for local-only addresses."""
    url = config.PUBLIC_URL.rstrip("/") + "/app/videos"
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return ""
    if u.scheme not in ("http", "https") or not u.hostname:
        return ""
    if u.hostname.lower() in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        return ""
    return url


def _open_button():
    url = _public_link()
    if not url:
        return None
    return json.dumps({"inline_keyboard": [[{"text": "🎞 Buka PeakCut", "url": url}]]}, ensure_ascii=False)


def _hashtags(tags) -> list:
    if isinstance(tags, str):
        tags = re.split(r"[\s,]+", tags)
    out, seen = [], set()
    for tag in tags or []:
        s = re.sub(r"[^\w]", "", str(tag or "").strip().lstrip("#"), flags=re.UNICODE)
        if not s or s.casefold() in seen:
            continue
        seen.add(s.casefold())
        out.append(s)
        if len(out) >= 5:
            break
    return out


def _reply(token: str, chat_id, text: str, reply_markup=None) -> bool:
    data = {"chat_id": str(chat_id), "text": _html_cut(text, MESSAGE_SAFE), "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = reply_markup if isinstance(reply_markup, str) else json.dumps(reply_markup, ensure_ascii=False)
    ok, res = _api(token, "sendMessage", data=data, timeout=30)
    if not ok:
        _patch_state(last_error=f"sendMessage: {res}"[:300])
    return ok


def _kbd(rows) -> str:
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def _empty_kb() -> str:
    return json.dumps({"inline_keyboard": []})


def _cb(action: str, pend: dict) -> str:
    """Short callback data: Telegram allows 64 bytes, so the chat is never repeated in it."""
    return f"cf:{action}:{pend.get('nonce') or ''}"


def _answer_cb(token: str, cq_id, text: str = "") -> None:
    """Stop the button's spinner. A failure here is never worth reporting to the chat."""
    if not cq_id:
        return
    data = {"callback_query_id": str(cq_id)}
    if text:
        data["text"] = _plain_cut(text, 190)
    try:
        _api(token, "answerCallbackQuery", data=data, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def _edit(token: str, chat_id, message_id, text: str, reply_markup=None) -> bool:
    """Change a card the bot sent; a card too old to edit is replaced by a new message."""
    text = _html_cut(text, MESSAGE_SAFE)
    if message_id:
        data = {"chat_id": str(chat_id), "message_id": int(message_id), "text": text, "parse_mode": "HTML"}
        if reply_markup is not None:
            data["reply_markup"] = reply_markup if isinstance(reply_markup, str) else _kbd(reply_markup)
        ok, res = _api(token, "editMessageText", data=data, timeout=30)
        if ok or "message is not modified" in str(res).lower():
            return True
    return _reply(token, chat_id, text, reply_markup)


def _clock(sec) -> str:
    """A length as h:mm:ss, or m:ss under an hour."""
    s = max(0, int(round(_number(sec))))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_RANGE_RE = re.compile(
    r"^(\d+(?::\d+){0,2}(?:\.\d+)?)\s*(?:-|–|—|~|\.\.|sampai|s/d|to|,|\s+)\s*(\d+(?::\d+){0,2}(?:\.\d+)?)$",
    re.IGNORECASE)


def _parse_time(tok: str) -> float:
    """'12' -> 12 minutes; '12:30' -> 12 min 30 s; '1:23:45' -> hours, minutes, seconds."""
    tok = str(tok or "").strip().replace(",", ".")
    if ":" in tok:
        bits = tok.split(":")
        if len(bits) > 3 or not all(re.fullmatch(r"\d+", b) for b in bits):
            raise ValueError("Waktu harus angka, contoh <code>12:30</code> atau <code>1:23:45</code>.")
        nums = [int(b) for b in bits]
        if len(bits) == 2:                      # minutes:seconds
            m, s = nums
            if s >= 60:
                raise ValueError("Detik harus 0–59, contoh <code>12:30</code>.")
            return float(m * 60 + s)
        h, m, s = nums                          # hours:minutes:seconds
        if m >= 60 or s >= 60:
            raise ValueError("Menit dan detik harus 0–59, contoh <code>1:23:45</code>.")
        return float(h * 3600 + m * 60 + s)
    try:
        return float(tok) * 60.0
    except ValueError:
        raise ValueError("Waktu harus angka, contoh <code>12-45</code>.") from None


def _parse_range(text, duration: float = 0.0):
    """'12-45' or '1:23:45' -> (start, end) in seconds. Raises ValueError with a readable reason."""
    m = _RANGE_RE.match(str(text or "").strip())
    if not m:
        raise ValueError("Format rentang: <code>12-45</code> (menit) atau <code>1:23:45</code>.")
    start, end = _parse_time(m.group(1)), _parse_time(m.group(2))
    if end <= start:
        raise ValueError("Akhir bagian harus setelah awalnya, contoh <code>12-45</code>.")
    if end - start < 30:
        raise ValueError("Bagian video minimal 30 detik.")
    if duration and duration > 0:
        if start >= duration:
            raise ValueError(f"Awal bagian melewati durasi video ({_clock(duration)}).")
        if end > duration:
            raise ValueError(f"Akhir bagian melewati durasi video ({_clock(duration)}).")
    return start, end


def _video_lines(pend: dict) -> list:
    """Title, channel and length of the link waiting for confirmation."""
    raw_title = re.sub(r"\s+", " ", str(pend.get("title") or pend.get("url") or "video")).strip()
    out = [f"🎬 <b>{_esc(_plain_cut(raw_title, 120))}</b>"]
    uploader = re.sub(r"\s+", " ", str(pend.get("uploader") or "")).strip()
    if uploader:
        out.append(f"📺 {_esc(_plain_cut(uploader, 80))}")
    dur = _number(pend.get("duration"))
    if pend.get("live"):
        out.append("🔴 <b>Live</b>")
    elif dur > 0:
        out.append(f"⏱ Durasi: <b>{_clock(dur)}</b>")
    else:
        out.append("⏱ Durasi: <b>tidak diketahui</b>")
    return out


def _ask_text(pend: dict) -> str:
    c = load()
    lines = ["🆕 <b>Link diterima</b>", ""] + _video_lines(pend)
    lines += ["", "✂️ <b>Bagian video</b>",
              "Mau dibuat klip dari bagian mana?",
              "", f"🎯 Jumlah klip: <b>{int(pend.get('n') or c['max_clips'])}</b>",
              f"⏱ Durasi klip: <b>{c['min_len']}–{c['max_len']}</b> detik"]
    return _html_cut("\n".join(lines), MESSAGE_SAFE)


def _ask_kb(pend: dict) -> str:
    return _kbd([[{"text": "⏱ Seluruh video", "callback_data": _cb("all", pend)},
                  {"text": "✂️ Pilih menit", "callback_data": _cb("pick", pend)}],
                 [{"text": "❌ Batal", "callback_data": _cb("cancel", pend)}]])


def _range_prompt(pend: dict) -> str:
    lines = ["✂️ <b>Pilih bagian video</b>", ""] + _video_lines(pend)
    lines += ["", "Kirim rentang waktu dalam menit:",
              "<code>12-45</code> → menit 12 sampai 45",
              "<code>1:23:45</code> → jam:menit:detik",
              "", "Ketik <code>semua</code> untuk seluruh video, atau <code>/batal</code>."]
    return _html_cut("\n".join(lines), MESSAGE_SAFE)


def _range_kb(pend: dict) -> str:
    return _kbd([[{"text": "❌ Batal", "callback_data": _cb("cancel", pend)}]])


def _confirm_text(pend: dict) -> str:
    c = load()
    start = pend.get("start")
    lines = ["✅ <b>Bagian dipilih</b>", ""] + _video_lines(pend)
    lines.append("")
    if start is None:
        lines.append("✂️ Bagian: <b>Seluruh video</b>")
    else:
        start, end = _number(start), _number(pend.get("end"))
        lines.append(f"✂️ Bagian: <b>{_clock(start)} – {_clock(end)}</b> ({_clock(end - start)})")
    lines += [f"🎯 Jumlah klip: <b>{int(pend.get('n') or c['max_clips'])}</b>",
              f"⏱ Durasi klip: <b>{c['min_len']}–{c['max_len']}</b> detik",
              "", "Proses sekarang?"]
    return _html_cut("\n".join(lines), MESSAGE_SAFE)


def _confirm_kb(pend: dict) -> str:
    return _kbd([[{"text": "✅ Mulai", "callback_data": _cb("go", pend)},
                  {"text": "✏️ Ubah", "callback_data": _cb("edit", pend)}],
                 [{"text": "❌ Batal", "callback_data": _cb("cancel", pend)}]])


def _chosen_text(pend: dict) -> str:
    raw_title = re.sub(r"\s+", " ", str(pend.get("title") or pend.get("url") or "video")).strip()
    start = pend.get("start")
    part = "⏱ Seluruh video" if start is None else f"✂️ Bagian {_clock(start)} – {_clock(pend.get('end'))}"
    return _html_cut(f"✅ <b>Diproses</b>\n\n🎬 <b>{_esc(_plain_cut(raw_title, 120))}</b>\n{part}\n"
                     "📊 Pantau dengan <code>/status</code>", MESSAGE_SAFE)


def test() -> dict:
    """Check the saved token and chat: getMe, then one test message."""
    c = load()
    if not c["token"]:
        raise ValueError("Save a bot token first.")
    if not c["chat_id"]:
        raise ValueError("Save a chat ID first. Send /start to your bot to see your chat ID.")
    ok, me = _api(c["token"], "getMe", timeout=20)
    if not ok:
        _patch_state(last_error=f"getMe: {me}"[:300])
        raise ValueError(f"The bot token was refused: {me}")
    username = (me or {}).get("username") or ""
    _patch_state(username=username)
    ok, res = _api(c["token"], "sendMessage",
                   data={"chat_id": c["chat_id"], "parse_mode": "HTML",
                         "text": "🔌 <b>PeakCut</b>\n✅ Tes koneksi berhasil. Bot sudah terhubung."}, timeout=20)
    if not ok:
        _patch_state(last_error=f"sendMessage: {res}"[:300])
        raise ValueError(f"The test message could not be sent: {res}")
    _patch_state(last_error="", last_ok=time.time(), username=username)
    return {"ok": True, "username": username}


# ------------------------------------------------------------------ bot thread
def start() -> None:
    global _started
    if _started:
        return
    _started = True
    if on_clip_ready not in jobs.on_clip_ready:
        jobs.on_clip_ready.append(on_clip_ready)
    if on_job_done not in jobs.on_job_done:
        jobs.on_job_done.append(on_job_done)
    threading.Thread(target=_deliver_loop, name="telegram-deliver", daemon=True).start()
    threading.Thread(target=_cleanup_loop, name="telegram-cleanup", daemon=True).start()
    threading.Thread(target=_supervise, name="telegram-supervisor", daemon=True).start()


def _supervise() -> None:
    global _poll_thread, _poll_token, _stop
    while True:
        try:
            c = load()
            want = bool(c["enabled"] and c["token"])
            alive = bool(_poll_thread and _poll_thread.is_alive() and not _stop.is_set())
            if want and (not alive or _poll_token != c["token"]):
                if _poll_thread and _poll_thread.is_alive():
                    _stop.set()
                    _poll_thread.join(timeout=45)
                _stop = threading.Event()
                _poll_token = c["token"]
                _poll_thread = threading.Thread(target=_poll_loop, args=(c["token"], _stop),
                                                name="telegram-poll", daemon=True)
                _poll_thread.start()
                threading.Thread(target=_resume_pending, name="telegram-resume", daemon=True).start()
            elif not want and alive:
                _stop.set()
                _poll_thread.join(timeout=45)
                _poll_thread = None
                _poll_token = ""
        except Exception:  # noqa: BLE001 - the supervisor must keep running
            traceback.print_exc()
        time.sleep(2)


def _poll_loop(token: str, stop: threading.Event) -> None:
    first = True
    delay = 1.0
    while not stop.is_set():
        c = load()
        if not c["enabled"] or c["token"] != token:
            break
        offset = int(_state().get("offset") or 0)
        ok, res = _api(token, "getUpdates",
                       data={"timeout": 20, "offset": offset,
                             "allowed_updates": json.dumps(["message", "callback_query"])},
                       timeout=35)
        if stop.is_set():
            break
        if not ok:
            _patch_state(last_error=f"getUpdates: {res}"[:300])
            stop.wait(delay)
            delay = min(15.0, delay * 1.6)
            continue
        delay = 1.0
        if _state().get("last_error", "").startswith("getUpdates:"):
            _patch_state(last_error="")
        newest = offset
        had_offset = offset != 0
        for u in res if isinstance(res, list) else []:
            try:
                upd = int(u.get("update_id") or 0)
            except (TypeError, ValueError):
                continue
            newest = max(newest, upd + 1)
            if newest != offset:                 # remember each update: a restart never runs a command twice
                _patch_state(offset=newest)
                offset = newest
            cq = u.get("callback_query")
            if isinstance(cq, dict):
                try:
                    _handle_callback(cq, c)
                except Exception:  # noqa: BLE001 - one bad tap must not stop the bot
                    traceback.print_exc()
                continue
            msg = u.get("message") or u.get("edited_message") or {}
            if not isinstance(msg, dict) or not msg.get("text"):
                continue
            if first and not had_offset and time.time() - float(msg.get("date") or 0) > 90:
                continue                    # first ever run: ignore commands sent before the bot was set up
            try:
                _handle_message(msg, c)
            except Exception:  # noqa: BLE001 - one bad command must not stop the bot
                traceback.print_exc()
        first = False


# ------------------------------------------------------------------ commands
HELP = """🎬 <b>PeakCut Bot</b>
<i>Klip otomatis dari link video.</i>

🚀 <b>Buat klip</b>
<code>/clip &lt;link&gt; [jumlah]</code>
Pilih dulu bagian videonya, lalu konfirmasi.

✂️ <b>Bagian video</b>
<code>12-45</code> · <code>1:23:45</code> · <code>semua</code>
<code>/rentang 12 45</code> · <code>/batal</code>

📊 <b>Pantau</b>
<code>/status</code> — progres job
<code>/settings</code> — setelan aktif

⚙️ <b>Atur default</b>
<code>/jumlah 3</code> · <code>/min 15</code> · <code>/max 45</code>
<code>/setrender cepat|penuh</code>

❓ <code>/help</code> — bantuan ini"""


def _owner_uid(c: dict) -> str:
    uid = c.get("owner") or ""
    if uid:
        return uid
    if not config.ACCOUNTS:
        try:
            return auth.local_user().id
        except Exception:  # noqa: BLE001
            return ""
    try:
        import sqlalchemy as sa
        with db.engine.connect() as conn:
            row = conn.execute(sa.select(db.users.c.id).where(
                db.users.c.is_admin == sa.true(), db.users.c.disabled == sa.false()).order_by(db.users.c.created_at)).first()
            return row[0] if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _handle_message(msg: dict, c: dict) -> None:
    token = c["token"]
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    text = str(msg.get("text") or "").strip()
    if not text or not chat_id:
        return
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()
    authorized = bool(c.get("chat_id")) and chat_id == str(c["chat_id"])
    if not authorized:
        if cmd == "/start" and not c.get("chat_id"):
            _reply(token, chat_id, f"💬 Chat ID kamu: <code>{_esc(chat_id)}</code>\n"
                                   "Salin ke PeakCut → Settings → Telegram → Chat ID, lalu Save.")
        return
    owner = _owner_uid(c)
    if not owner:
        _reply(token, chat_id, "⚠️ Akun pemilik belum diatur. Simpan ulang Settings → Telegram dari akun admin.")
        return
    with ctx.as_user(owner):
        try:
            pend = _pending_get(chat_id)
            if pend and not text.startswith("/"):
                _range_text(pend, text, token, chat_id)
            else:
                _command(cmd, parts, token, chat_id)
        except Exception as e:  # noqa: BLE001
            _reply(token, chat_id, f"❌ Terjadi kesalahan: {_esc(str(e)[:300])}")


def _command(cmd: str, parts: list, token: str, chat_id: str) -> None:
    if cmd in ("/start", "/help"):
        _reply(token, chat_id, HELP)
        return
    if cmd == "/settings":
        c = load()
        mode = "video (dengan preview)" if c["mode"] == "video" else "document (file asli)"
        transcript = ("cepat (berhenti saat klip cukup)" if c["transcript"] == "fast"
                      else "penuh (transkrip lengkap)")
        text = "\n".join([
            "⚙️ <b>Setelan Telegram</b>",
            f"{'🟢' if c['enabled'] else '🔴'} Bot: <b>{'aktif' if c['enabled'] else 'nonaktif'}</b>",
            f"💬 Chat ID: <code>{_esc(c['chat_id'])}</code>",
            f"📤 Kirim sebagai: <b>{mode}</b>",
            f"🎯 Jumlah klip: <b>{int(c['max_clips'])}</b>",
            f"⏱ Durasi: <b>{int(c['min_len'])}–{int(c['max_len'])}</b> detik",
            f"📝 Transkripsi: <b>{transcript}</b>",
        ])
        _reply(token, chat_id, text)
        return
    if cmd == "/status":
        _reply(token, chat_id, _status_text())
        return
    if cmd in ("/jumlah", "/min", "/max"):
        key = {"jumlah": "max_clips", "min": "min_len", "max": "max_len"}[cmd[1:]]
        hint = {"jumlah": ("<code>/jumlah &lt;angka&gt;</code> (1–20)", 20),
                "min": ("<code>/min &lt;detik&gt;</code> (5–120)", 120),
                "max": ("<code>/max &lt;detik&gt;</code> (10–180)", 180)}[cmd[1:]]
        if len(parts) < 2:
            _reply(token, chat_id, f"⚠️ Pakai: {hint[0]}")
            return
        try:
            n = int(parts[1])
        except ValueError:
            _reply(token, chat_id, f"⚠️ Pakai: {hint[0]}")
            return
        try:
            c = save({key: n})
        except ValueError as e:
            _reply(token, chat_id, f"⚠️ Tidak bisa: {_esc(e)}")
            return
        label = {"max_clips": "Jumlah klip", "min_len": "Durasi minimal", "max_len": "Durasi maksimal"}[key]
        unit = "klip" if key == "max_clips" else "detik"
        _reply(token, chat_id, f"✅ Tersimpan: <b>{label}</b> = <code>{_esc(c[key])}</code> {unit}")
        return
    if cmd == "/setrender":
        if len(parts) < 2:
            _reply(token, chat_id, "⚠️ Pakai: <code>/setrender cepat</code> atau <code>/setrender penuh</code>")
            return
        try:
            c = save({"transcript": parts[1]})
        except ValueError as e:
            _reply(token, chat_id, f"⚠️ Tidak bisa: {_esc(e)}")
            return
        if c["transcript"] == "fast":
            text = "🎬 Mode transkripsi: <b>cepat</b> — berhenti saat klip cukup."
        else:
            text = "🎬 Mode transkripsi: <b>penuh</b> — transkrip lengkap, bisa dipakai lagi."
        _reply(token, chat_id, text)
        return
    if cmd == "/batal":
        if _pending_get(chat_id):
            _pending_drop(chat_id)
            _reply(token, chat_id, "❌ <b>Dibatalkan.</b>\nTidak ada job yang dibuat.")
        else:
            _reply(token, chat_id, "ℹ️ Tidak ada konfirmasi yang menunggu.")
        return
    if cmd == "/rentang":
        pend = _pending_get(chat_id)
        if not pend:
            _reply(token, chat_id, "⚠️ Belum ada link yang menunggu.\n"
                                   "Kirim <code>/clip &lt;link&gt;</code> dulu.")
            return
        if len(parts) < 2:
            _reply(token, chat_id, "⚠️ Pakai: <code>/rentang 12 45</code> atau <code>/rentang 12-45</code>")
            return
        _range_text(pend, " ".join(parts[1:]), token, chat_id)
        return
    if cmd == "/clip":
        _clip_command(parts, token, chat_id)
        return
    _reply(token, chat_id, "⚠️ Perintah tidak dikenal.\n\n" + HELP)


def _clip_command(parts: list, token: str, chat_id: str) -> None:
    if len(parts) < 2:
        _reply(token, chat_id, "⚠️ <b>Link belum diisi</b>\n\n"
                               "Pakai: <code>/clip &lt;link&gt; [jumlah]</code>\n"
                               "Contoh: <code>/clip https://youtu.be/xxx 3</code>")
        return
    url = parts[1].strip()[:500]
    if not media.site_allowed(url):
        _reply(token, chat_id, "⚠️ Link harus link video dari YouTube, Twitch, atau Kick.\n"
                               "Contoh: <code>/clip https://youtu.be/xxx 3</code>")
        return
    c = load()
    n = c["max_clips"]
    if len(parts) >= 3:
        try:
            n = int(parts[2])
        except ValueError:
            _reply(token, chat_id, "⚠️ Jumlah klip harus berupa angka 1–20.\n"
                                   "Contoh: <code>/clip https://youtu.be/xxx 3</code>")
            return
        if not 1 <= n <= 20:
            _reply(token, chat_id, "⚠️ Jumlah klip harus 1–20.\n"
                                   "Contoh: <code>/clip https://youtu.be/xxx 3</code>")
            return
    if tools.missing():
        _reply(token, chat_id, "❌ ffmpeg belum terpasang di server ini, jadi klip belum bisa dibuat.")
        return
    if loadmod.disk_full():
        _reply(token, chat_id, "❌ Ruang disk server hampir penuh. Hapus video lama dulu atau coba lagi nanti.")
        return
    if jobs.busy_count() >= config.MAX_ACTIVE_JOBS_PER_USER:
        _reply(token, chat_id, "⏳ Masih ada video yang sedang diproses. Tunggu selesai, lalu cek <code>/status</code>.")
        return
    try:
        brain.require_ai()
    except ValueError as e:
        _reply(token, chat_id, f"❌ AI belum siap: {_esc(str(e)[:300])}")
        return
    _typing(token, chat_id, "typing")
    try:
        info = media.info(url) or {}
    except Exception:  # noqa: BLE001 - a link whose details cannot be read is still worth confirming
        info = {}
    dur = _number(info.get("duration"))
    pend = {"nonce": secrets.token_hex(3), "url": url, "n": n,
            "title": _plain_cut(re.sub(r"\s+", " ", str(info.get("title") or "")).strip(), 200),
            "uploader": _plain_cut(re.sub(r"\s+", " ", str(info.get("uploader") or "")).strip(), 100),
            "duration": dur if dur > 0 else 0.0, "live": bool(info.get("is_live")),
            "stage": "ask", "start": None, "end": None}
    pend = _pending_put(chat_id, pend)
    _reply(token, chat_id, _ask_text(pend), reply_markup=_ask_kb(pend))


def _range_text(pend: dict, text: str, token: str, chat_id: str) -> None:
    """The owner typed the part of the video (or 'semua'): show it for a final yes."""
    word = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    if word in ("semua", "seluruh", "seluruh video", "full", "all", "tanpa potong"):
        pend = _pending_put(chat_id, {**pend, "start": None, "end": None, "stage": "confirm"})
        _reply(token, chat_id, _confirm_text(pend), reply_markup=_confirm_kb(pend))
        return
    try:
        start, end = _parse_range(text, _number(pend.get("duration")))
    except ValueError as e:
        _reply(token, chat_id, f"⚠️ {e}\n\n"
                               "Kirim rentang seperti <code>12-45</code> atau <code>1:23:45</code>.\n"
                               "Ketik <code>semua</code> untuk seluruh video, atau <code>/batal</code>.")
        return
    pend = _pending_put(chat_id, {**pend, "start": start, "end": end, "stage": "confirm"})
    _reply(token, chat_id, _confirm_text(pend), reply_markup=_confirm_kb(pend))


def _start_job(pend: dict, token: str, chat_id: str) -> None:
    """Create the job after the owner confirmed the link (and its part of the video)."""
    url = str(pend.get("url") or "")
    c = load()
    n = int(pend.get("n") or c["max_clips"])
    if tools.missing():
        _reply(token, chat_id, "❌ ffmpeg belum terpasang di server ini, jadi klip belum bisa dibuat.")
        return
    if loadmod.disk_full():
        _reply(token, chat_id, "❌ Ruang disk server hampir penuh. Hapus video lama dulu atau coba lagi nanti.")
        return
    if jobs.busy_count() >= config.MAX_ACTIVE_JOBS_PER_USER:
        _reply(token, chat_id, "⏳ Masih ada video yang sedang diproses. Tunggu selesai, lalu cek <code>/status</code>.")
        return
    try:
        brain.require_ai()
    except ValueError as e:
        _reply(token, chat_id, f"❌ AI belum siap: {_esc(str(e)[:300])}")
        return
    _typing(token, chat_id, "typing")
    reuse = _find_full_transcript(url) if c["transcript"] == "full" else None
    opts = {"max_clips": n, "min_len": c["min_len"], "max_len": c["max_len"], "transcript": c["transcript"]}
    if reuse:
        opts["lang"] = (reuse.get("options") or {}).get("lang") or "en"
    ranged = pend.get("start") is not None and pend.get("end") is not None
    if ranged:
        opts["range_start"] = float(pend["start"])
        opts["range_end"] = float(pend["end"])
    try:
        job = jobs.create({"type": "url", "url": url, "name": url}, opts, enqueue=False, creator=None)
    except (ValueError, TypeError) as e:
        _reply(token, chat_id, f"❌ Tidak bisa membuat job: {_esc(str(e)[:300])}")
        return
    job["telegram_notify"] = True
    if reuse:
        job["reuse_words"] = str(Path(reuse["dir"]) / "words.json")
    jobs.save(job)
    jobs.enqueue(job)
    mode_name = "cepat" if c["transcript"] == "fast" else "penuh"
    shown = (job.get("source") or {}).get("name") or job.get("title") or pend.get("title") or url
    shown = _plain_cut(re.sub(r"\s+", " ", str(shown)).strip(), 120)
    lines = ["✅ <b>Diterima!</b>",
             f"🎬 <b>{_esc(shown)}</b>",
             f"🆔 <code>{_esc(job.get('id') or '')}</code>"]
    if ranged:
        lines.append(f"✂️ Bagian: <b>{_clock(pend['start'])} – {_clock(pend['end'])}</b>")
    lines += [f"🎯 Jumlah klip: <b>{n}</b>",
              f"⏱ Durasi: <b>{c['min_len']}–{c['max_len']}</b> detik",
              f"⚡ Transkripsi: <b>{mode_name}</b>"]
    if reuse:
        lines.append("♻️ Memakai transkrip tersimpan dari video ini.")
    lines.append("📊 Pantau dengan <code>/status</code>")
    _reply(token, chat_id, "\n".join(lines), reply_markup=_open_button())


def _handle_callback(cq: dict, c: dict) -> None:
    """An inline button was tapped: act on the confirmation waiting in that chat."""
    token = c["token"]
    cq_id = cq.get("id")
    msg = cq.get("message") if isinstance(cq.get("message"), dict) else {}
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    message_id = msg.get("message_id")
    data = str(cq.get("data") or "")
    if not chat_id or chat_id != str(c.get("chat_id") or ""):
        _answer_cb(token, cq_id, "⚠️ Bukan chat ini.")
        return
    bits = data.split(":")
    if len(bits) != 3 or bits[0] != "cf" or bits[1] not in ("all", "pick", "cancel", "go", "edit"):
        _answer_cb(token, cq_id)
        return
    action, nonce = bits[1], bits[2]
    owner = _owner_uid(c)
    if not owner:
        _answer_cb(token, cq_id, "⚠️ Akun pemilik belum diatur.")
        return
    with ctx.as_user(owner):
        pend = _pending_get(chat_id)
        if not pend or str(pend.get("nonce") or "") != nonce:
            _answer_cb(token, cq_id, "⌛ Konfirmasi ini sudah kedaluwarsa. Kirim /clip lagi.")
            _edit(token, chat_id, message_id,
                  "⌛ <b>Konfirmasi kedaluwarsa.</b>\nKirim <code>/clip &lt;link&gt;</code> lagi untuk mulai.",
                  _empty_kb())
            return
        if action == "pick":
            _pending_put(chat_id, {**pend, "stage": "range", "start": None, "end": None})
            _answer_cb(token, cq_id, "✏️ Kirim rentangnya di chat.")
            _edit(token, chat_id, message_id, _range_prompt(pend), _range_kb(pend))
            return
        if action == "edit":
            _pending_put(chat_id, {**pend, "stage": "range", "start": None, "end": None})
            _answer_cb(token, cq_id, "✏️ Kirim rentang baru.")
            _edit(token, chat_id, message_id, _range_prompt(pend), _range_kb(pend))
            return
        if action == "cancel":
            _pending_drop(chat_id)
            _answer_cb(token, cq_id, "Dibatalkan.")
            _edit(token, chat_id, message_id, "❌ <b>Dibatalkan.</b>\nTidak ada job yang dibuat.", _empty_kb())
            return
        # all / go: the confirmation is used up before the job is made, so a second tap cannot make a second job
        _pending_drop(chat_id)
        _answer_cb(token, cq_id)
        if action == "all":
            pend = {**pend, "start": None, "end": None}
        _edit(token, chat_id, message_id, _chosen_text(pend), _empty_kb())
        _start_job(pend, token, chat_id)


def _find_full_transcript(url: str):
    """An earlier finished job for this link whose full transcript can be used again (penuh mode only)."""
    for j in jobs.list_jobs():
        if j.get("kind") != "video" or j.get("status") != "done" or j.get("stopped_early"):
            continue
        if (j.get("source") or {}).get("url") != url:
            continue
        if (j.get("options") or {}).get("transcript") != "full":
            continue
        if (Path(j["dir"]) / "words.json").is_file():
            return j
    return None


def _job_state(job: dict):
    status = str(job.get("status") or "")
    if status == "done":
        return "✅", "selesai"
    if status == "error":
        if (str(job.get("error") or "") == jobs.CANCELLED
                or str(job.get("stage") or "") == "Cancelled"):
            return "⏹", "dibatalkan"
        return "❌", "gagal"
    if status == "queued":
        return "⏳", "menunggu"
    if status == "running":
        return "⏳", "diproses"
    if status == "live":
        return "🔴", "langsung"
    return "•", status or "?"


def _status_text() -> str:
    js = jobs.list_jobs()
    active = [j for j in js if j.get("status") in ("queued", "running", "live")]
    recent = [j for j in js if j.get("status") not in ("queued", "running", "live")][:3]
    parts = ["📊 <b>Status PeakCut</b>"]
    if active:
        parts += ["", "⏳ <b>Sedang diproses</b>"]
        for j in active[:6]:
            parts += ["", _job_line(j)]
    else:
        parts += ["", "💤 <i>Tidak ada job yang sedang berjalan.</i>"]
    if recent:
        parts += ["", "──────────", "✅ <b>Terakhir</b>"]
        for j in recent:
            parts += ["", _job_line(j)]
    return _html_cut("\n".join(parts), MESSAGE_SAFE)


def _job_line(job: dict) -> str:
    p = jobs.public(job)
    name = (p.get("title") or (p.get("source") or {}).get("url") or "Video")
    name = _plain_cut(re.sub(r"\s+", " ", str(name)).strip(), 60)
    target = int((job.get("options") or {}).get("max_clips") or 0)
    clips = [x for x in (p.get("clips") or []) if x.get("status") != "dropped"]
    done = sum(1 for x in clips if x.get("status") == "done")
    bad = sum(1 for x in clips if x.get("status") == "error")
    try:
        pct = max(0, min(100, int(round(float(p.get("progress") or 0) * 100))))
    except (TypeError, ValueError):
        pct = 0
    icon, label = _job_state(p)
    out = [f"🎬 <b>{_esc(name)}</b>",
           f"<code>{_esc(p.get('id') or '')}</code> · {icon} {label}",
           f"{_bar(pct)} {pct}%"]
    stage = _plain_cut(re.sub(r"\s+", " ", str(p.get("stage") or "")).strip(), 80)
    if stage:
        out.append(f"📝 {_esc(stage)}")
    tail = f"🎯 Klip: {done}/{target}"
    if bad:
        tail += f" ({bad} gagal)"
    out.append(tail)
    if p.get("error"):
        err_text = re.sub(r"\s+", " ", str(p["error"])).strip()
        out.append(f"❗ {_esc(_plain_cut(err_text, 160))}")
    return "\n".join(out)


# ------------------------------------------------------------------ delivering finished clips
def _job_link() -> str:
    return config.PUBLIC_URL.rstrip("/") + "/app/videos"


def on_clip_ready(job: dict, clip: dict) -> None:
    """Called by the job worker once a clip is rendered."""
    try:
        c = load()
        if not (c["enabled"] and c["token"] and c["chat_id"]):
            return
        if clip.get("status") != "done" or (clip.get("telegram") or {}).get("sent") or clip.get("local_deleted"):
            return
        uid = ctx.uid_or_none() or job.get("user")
        if not uid:
            return
        clip["telegram_pending"] = time.time()      # saved: after a restart or crash this clip is tried again
        jobs.save(job)
        _enqueue(uid, job["id"], clip["id"])
    except Exception:  # noqa: BLE001 - a failed queue put must not break the render
        traceback.print_exc()


def _resume_pending() -> None:
    """Queue clips that were waiting to be sent when PeakCut stopped (or the bot was switched off mid-way)."""
    try:
        c = load()
        if not (c["enabled"] and c["token"] and c["chat_id"]):
            return
        for uid in auth.user_ids():
            try:
                with ctx.as_user(uid):
                    for job in jobs.list_jobs():
                        if job.get("status") in ("queued", "running"):
                            continue
                        changed = False
                        for clip in job.get("clips") or []:
                            if clip.get("status") != "done" or clip.get("local_deleted") or not clip.get("telegram_pending"):
                                continue
                            tg = clip.get("telegram") or {}
                            if tg.get("sent") is True or tg.get("sent") is False:
                                clip.pop("telegram_pending", None)
                                changed = True
                                continue
                            if not clip.get("file"):
                                continue
                            _enqueue(uid, job["id"], clip["id"])
                        if changed:
                            jobs.save(job)
            except Exception:  # noqa: BLE001 - one account's jobs must not stop the others
                traceback.print_exc()
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def on_job_done(job: dict) -> None:
    uid = ctx.uid_or_none() or job.get("user")
    if not uid:
        return
    try:
        # A clip that was already sent before a restart, or one left waiting while the bot was off, is queued now.
        c = load()
        if c["enabled"] and c["token"] and c["chat_id"]:
            for clip in job.get("clips") or []:
                if clip.get("status") != "done" or clip.get("local_deleted") or not clip.get("telegram_pending"):
                    continue
                if "sent" in (clip.get("telegram") or {}):
                    continue
                if clip.get("file"):
                    _enqueue(uid, job["id"], clip["id"])
    except Exception:  # noqa: BLE001
        traceback.print_exc()
    if job.get("telegram_notify"):
        threading.Thread(target=_notify_done, args=(uid, job["id"]), daemon=True).start()


def _summary_text(job: dict, p: dict) -> str:
    target = int((job.get("options") or {}).get("max_clips") or 0)
    clips = [x for x in (p.get("clips") or []) if x.get("status") != "dropped"]
    done = sum(1 for x in clips if x.get("status") == "done")
    raw_title = re.sub(r"\s+", " ", str(p.get("title") or (p.get("source") or {}).get("url") or "video")).strip()
    title = _esc(_plain_cut(raw_title, 80))
    if p.get("status") == "error":
        reason_raw = str(p.get("error") or p.get("stage") or "")
        if reason_raw == jobs.CANCELLED or p.get("stage") == "Cancelled":
            return _html_cut("\n".join(["⏹ <b>Dibatalkan</b>", f"🎬 <b>{title}</b>"]), MESSAGE_SAFE)
        return _html_cut("\n".join([
            "❌ <b>Gagal memproses</b>",
            f"🎬 <b>{title}</b>",
            "",
            f"❗ {_esc(_plain_cut(reason_raw or 'Terjadi kesalahan.', 300))}",
        ]), MESSAGE_SAFE)
    lines = ["✅ <b>Selesai!</b>",
             f"🎬 <b>{title}</b>",
             f"📦 {done}/{target} klip berhasil dibuat"]
    failed = sum(1 for x in clips if (x.get("telegram") or {}).get("sent") is False)
    if failed:
        lines.append(f"⚠️ {failed} klip gagal dikirim — file disimpan 24 jam")
    if job.get("stopped_early"):
        lines.append("⚡ Transkripsi dihentikan lebih awal (mode cepat).")
    return _html_cut("\n".join(lines), MESSAGE_SAFE)


def _notify_done(uid: str, jid: str) -> None:
    try:
        _wait_pending(jid)              # the clips go out first; the summary comes last
        with ctx.as_user(uid):
            job = jobs.get(jid)
            if not job:
                return
            c = load()
            if not (c["enabled"] and c["token"] and c["chat_id"]):
                return
            p = jobs.public(job)
            _reply(c["token"], c["chat_id"], _summary_text(job, p), reply_markup=_open_button())
    except Exception:  # noqa: BLE001
        traceback.print_exc()


def _deliver_loop() -> None:
    while True:
        try:
            uid, jid, cid = _deliver_q.get()
        except Exception:  # noqa: BLE001
            continue
        try:
            _deliver(uid, jid, cid)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            try:
                _force_failed(uid, jid, cid, "Terjadi kesalahan saat mengirim klip.")
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        finally:
            _finish(jid, cid)


def _fmt_len(sec: float) -> str:
    sec = max(0, int(round(sec)))
    return f"{sec // 60}:{sec % 60:02d}"


def _number(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _caption(job: dict, clip: dict) -> str:
    raw_title = re.sub(r"\s+", " ", str(clip.get("title") or clip.get("hook") or "Clip")).strip()
    lines = [f"🎬 <b>{_esc(_plain_cut(censor.censor(raw_title), 140))}</b>"]
    meta = []
    if clip.get("score"):
        meta.append(f"⭐ Skor {_esc(clip['score'])}/100")
    dur = _number(clip.get("end")) - _number(clip.get("start"))
    if dur > 0:
        meta.append(f"⏱ {_fmt_len(dur)}")
    tags = _hashtags(clip.get("hashtags") or [])
    body = []
    if meta:
        body.append(" · ".join(meta))
    if tags:
        body.append("🏷 " + " ".join("#" + _esc(t) for t in tags))
    if body:
        lines.append("")
        lines += body
    return _html_cut("\n".join(lines), CAPTION_SAFE)


def _details(clip: dict) -> str:
    raw_title = censor.censor(re.sub(r"\s+", " ", str(clip.get("title") or clip.get("hook") or "")).strip())
    raw_hook = censor.censor(re.sub(r"\s+", " ", str(clip.get("hook") or "")).strip())
    desc = censor.censor(str(clip.get("description") or "").strip())
    hook_diff = bool(raw_hook) and raw_hook.lower() != raw_title.lower()
    if not desc and not hook_diff:
        return ""
    lines = ["📝 <b>Detail klip</b>"]
    if hook_diff:
        lines += ["", f"💡 <b>Hook:</b> {_esc(_plain_cut(raw_hook, 300))}"]
    start, end = _number(clip.get("start")), _number(clip.get("end"))
    if end > start:
        lines += ["", f"⏱ <b>Durasi:</b> {_fmt_len(end - start)} · mulai {_fmt_len(start)} di video"]
    if desc:
        lines += ["", f"<blockquote>{_esc(_plain_cut(desc, 1600))}</blockquote>"]
    link = _public_link()
    if link:
        lines += ["", f'🔗 <a href="{_attr(link)}">Buka PeakCut</a>']
    return _html_cut("\n".join(lines), MESSAGE_SAFE)


def _send_file(token: str, chat_id: str, path: Path, mode: str, caption: str):
    field = "video" if mode == "video" else "document"
    data = {"chat_id": str(chat_id), "caption": _html_cut(caption, CAPTION_SAFE), "parse_mode": "HTML"}
    if mode == "video":
        data["supports_streaming"] = "true"
    try:
        with path.open("rb") as fh:
            files = {field: (path.name, fh, "video/mp4")}
            return _api(token, "sendVideo" if mode == "video" else "sendDocument",
                        data=data, files=files, timeout=300)
    except OSError as e:
        return False, f"The clip file could not be read: {e}"


def _remove_clip_files(job: dict, clip: dict) -> int:
    """Delete the rendered clip and its fetched source stretch, keeping the small cover and the metadata."""
    folder = Path(job["dir"]) / "clips"
    freed = 0
    name = clip.get("file")
    if name:
        p = folder / str(name)
        try:
            if p.is_file() and p.parent == folder:
                freed += p.stat().st_size
                p.unlink()
        except OSError:
            pass
    src = clip.get("src")
    if src:
        p = Path(src)
        try:
            if p.is_file() and p.parent == folder:
                freed += p.stat().st_size
                p.unlink()
        except OSError:
            pass
        clip["src"] = ""
        clip.pop("src_offset", None)
        clip.pop("src_end", None)
    clip["local_deleted"] = True
    return freed


def _fail_clip(job: dict, clip: dict, token: str, chat_id: str, mode: str, err: str) -> None:
    """Mark a clip as not sent, keep its file, and tell the owner where to find it."""
    err = str(err or "unknown error").replace(token or "\0", "***")
    err = re.sub(r"\s+", " ", err).strip()[:300]
    clip["telegram"] = {"sent": False, "error": err, "failed_at": time.time(), "mode": mode}
    clip.pop("telegram_pending", None)
    jobs.save(job)
    if not (token and chat_id):
        return
    title = _plain_cut(censor.censor(re.sub(r"\s+", " ", str(clip.get("title") or clip.get("hook") or clip.get("id"))).strip()), 80)
    lines = ["⚠️ <b>Klip gagal dikirim</b>", "", f"🎬 {_esc(title)}"]
    p = Path(job["dir"]) / "clips" / str(clip.get("file") or "")
    try:
        if p.is_file():
            lines.append(f"📦 Ukuran: {p.stat().st_size / (1024 * 1024):.1f} MB")
    except OSError:
        pass
    lines.append(f"❗ Alasan: {_esc(_plain_cut(err, 300))}")
    lines.append("🗂 File disimpan 24 jam di PeakCut.")
    link = _public_link()
    if link:
        lines += ["", f'🔗 <a href="{_attr(link)}">Buka PeakCut</a>']
    _reply(token, chat_id, _html_cut("\n".join(lines), MESSAGE_SAFE), reply_markup=_open_button())


def _force_failed(uid: str, jid: str, cid: str, err: str) -> None:
    with ctx.as_user(uid):
        job = jobs.get(jid)
        clip = next((x for x in (job or {}).get("clips", []) if x.get("id") == cid), None)
        if not job or not clip or clip.get("status") != "done" or clip.get("local_deleted"):
            return
        tg = clip.get("telegram") or {}
        if tg.get("sent") is True:
            return
        c = load()
        _fail_clip(job, clip, c["token"], c["chat_id"], c["mode"], err)


def _deliver(uid: str, jid: str, cid: str) -> None:
    with ctx.as_user(uid):
        job = jobs.get(jid)
        clip = next((x for x in (job or {}).get("clips", []) if x.get("id") == cid), None)
        if not job or not clip or clip.get("status") != "done":
            if job and clip and clip.pop("telegram_pending", None) is not None:
                jobs.save(job)
            return
        tg = clip.get("telegram") or {}
        if tg.get("sent") is True or clip.get("local_deleted"):
            if clip.pop("telegram_pending", None) is not None:
                jobs.save(job)
            return
        c = load()
        token, chat, mode = c["token"], c["chat_id"], c["mode"]
        if not (c["enabled"] and token and chat):
            return                    # left marked: tried again when the bot is switched back on
        folder = Path(job["dir"]) / "clips"
        path = folder / str(clip.get("file") or "")
        if not clip.get("file") or not path.is_file():
            _fail_clip(job, clip, token, chat, mode, "File klip tidak ditemukan di server.")
            return
        try:
            size = path.stat().st_size
        except OSError as e:
            _fail_clip(job, clip, token, chat, mode, f"File klip tidak bisa dibaca: {e}")
            return
        if size > MAX_UPLOAD:
            mb = size / (1024 * 1024)
            _fail_clip(job, clip, token, chat, mode, f"Ukuran file {mb:.1f} MB melebihi batas 50 MB Telegram.")
            return
        _typing(token, chat, "upload_video" if mode == "video" else "upload_document")
        caption = _caption(job, clip)
        ok, res = _send_file(token, chat, path, mode, caption)
        if ok:
            msg_id = res.get("message_id") if isinstance(res, dict) else None
            clip["telegram"] = {"sent": True, "at": time.time(), "message_id": msg_id, "mode": mode}
            clip.pop("telegram_pending", None)
            _remove_clip_files(job, clip)
            jobs.save(job)
            details = _details(clip)
            if details:
                _reply(token, chat, details)
        else:
            _fail_clip(job, clip, token, chat, mode, str(res))


# ------------------------------------------------------------------ cleaning up failed clips after 24 hours
def cleanup_failed() -> None:
    """Sent clips whose file is still around are cleaned; failed clips are removed after FAIL_KEEP."""
    now = time.time()
    for uid in auth.user_ids():
        try:
            with ctx.as_user(uid):
                for job in jobs.list_jobs():
                    changed = False
                    for clip in job.get("clips") or []:
                        if clip.get("local_deleted"):
                            continue
                        tg = clip.get("telegram") or {}
                        sent = tg.get("sent") is True
                        expired = tg.get("sent") is False and now - float(tg.get("failed_at") or 0) > FAIL_KEEP
                        if sent or expired:
                            _remove_clip_files(job, clip)
                            if expired:
                                clip["telegram"] = {**tg, "expired": True}
                            changed = True
                    if changed:
                        jobs.save(job)
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def _cleanup_loop() -> None:
    time.sleep(30)
    while True:
        try:
            cleanup_failed()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(900)
