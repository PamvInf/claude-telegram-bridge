#!/usr/bin/env python3
"""
Telegram bridge for autonomous/long Claude runs — message the user with
progress and ask BLOCKING questions that wait for the user's reply, while they
are away from the computer. No external dependencies (stdlib only).

CONVERSATIONS (multi-session, broker mode):
- Each Claude loop that runs `listen --name "..."` opens a CONVERSATION with a
  stable numeric id + descriptive name. The bot announces it ("Nueva
  conversación id: N — name") and can list the open ones.
- From Telegram you target a conversation by: /id N (switch active + replay
  Claude's last output), replying to one of its tagged messages, "#N: ..." or
  "name: ..." prefix, or /sessions menu.
- /contexto N shows a short context summary Claude wrote (set-context).
- /close N (or a stop word) closes a conversation: cuts its listen flow and bot
  comms, announces which one + why, and auto-switches the active one to the next
  (else "free"). Conversations whose listen loop hasn't heartbeated in
  TELEGRAM_CONV_TTL (default 1h) are auto-closed for inactivity.
- The internal stable key is the project dir (or --session/TELEGRAM_SESSION);
  the numeric id is only a user-facing handle. Inbox/heartbeat stay keyed by the
  internal key, so a Claude loop reclaims the SAME conversation across relaunches.

SECURITY (allowlist):
- The bot only SENDS to your own chat (TELEGRAM_CHAT_ID), so a random person who
  finds the bot can never SEE your messages.
- Inbound messages are accepted ONLY from allow-listed chat ids
  (TELEGRAM_ALLOWED_CHAT_IDS, comma-separated; defaults to TELEGRAM_CHAT_ID).
  Anyone else who writes to the bot is IGNORED.

Config — the skill's OWN .env (this skill dir / .env; gitignored), or OS env:
  TELEGRAM_BOT_TOKEN=123456:ABC...        # from @BotFather
  TELEGRAM_CHAT_ID=123456789              # your chat id (see `chat-id`)
  TELEGRAM_ALLOWED_CHAT_IDS=123456789     # optional; defaults to TELEGRAM_CHAT_ID
  TELEGRAM_ASK_TIMEOUT=21600              # optional; seconds `ask` waits (def 6h)
  TELEGRAM_LISTEN_TIMEOUT=21600           # optional; seconds `listen` waits (def 6h)
  TELEGRAM_CONV_TTL=3600                  # optional; inactivity close (def 1h)
  TELEGRAM_ANNOUNCE_RECLAIM=1             # optional; announce reclaim on listen (def 1)

Commands:
  telegram.py status                      # is it configured? + open conversations
  telegram.py chat-id                     # list recent chats to find your id
  telegram.py notify "text"               # send progress/info (non-blocking)
  telegram.py ask "question" [--timeout N] # ask + WAIT; prints the reply on stdout
  telegram.py listen [--name N] [--timeout N]  # open/reclaim a conversation; WAIT for msgs
  telegram.py set-context "summary"       # set this conversation's /contexto summary
  telegram.py close                       # self-close this conversation (when done)
  telegram.py test                        # end-to-end check (notify + ask round-trip)

ask/listen exit codes: 0 = message/reply on stdout, 3 = timed out, 2 = not
configured, 4 = conversation closed/aborted (a /close or stop enqueued STOP).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# Windows: the default console codec (cp1252) can't encode the emojis/arrows we
# print; force UTF-8 so notify/ask/status never crash on a UnicodeEncodeError.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

API = "https://api.telegram.org/bot{token}/{method}"

# Config lives INSIDE the skill (gitignored), not in the project that uses it.
SKILL_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_ROOT / ".env"


def _load_config() -> tuple[str, str, set[str]]:
    # OS env vars take precedence (handy for CI/overrides); otherwise read the
    # skill-local .env so the same config works from any project.
    env = dict(os.environ)
    if CONFIG_PATH.exists():
        for raw in CONFIG_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if "=" not in line or line.startswith("#"):
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k not in env or not env[k]:
                env[k] = v.strip().strip('"').strip("'")
    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat = (env.get("TELEGRAM_CHAT_ID") or "").strip()
    allowed_raw = (env.get("TELEGRAM_ALLOWED_CHAT_IDS") or chat).strip()
    allowed = {c.strip() for c in allowed_raw.split(",") if c.strip()}
    return token, chat, allowed


# ---------------------------------------------------------------------------
# Multi-session state. Lives OUTSIDE the skill's git repo.
# ---------------------------------------------------------------------------

STATE_DIR = Path(os.environ.get("TELEGRAM_STATE_DIR") or (Path.home() / ".telegram-bridge"))
SESS_DIR = STATE_DIR / "sessions"      # heartbeat: <key>.json  -> {"ts": ...}
INBOX_DIR = STATE_DIR / "inbox"        # <key>/<seq>.txt        -> queued messages
MSGMAP_PATH = STATE_DIR / "msgmap.json"  # {message_id: {"session": <key>, "ts": float}}
ACTIVE_PATH = STATE_DIR / "active_target"  # plain text: active conversation id
BROKER_PID = STATE_DIR / "broker.pid"  # liveness of the broker
HEARTBEAT_TTL = 90.0                   # a session is "live" if its heartbeat is younger
STOP_TOKEN = "\x00__STOP__"            # enqueued sentinel that tells a session to stop

# Conversations registry: id+name+context+lifecycle layered on the key-based
# inbox/heartbeat above. The numeric id is a user-facing handle; the internal
# key (dir/--session) is what inbox/heartbeat/msgmap stay keyed by.
CONVS_PATH = STATE_DIR / "conversations.json"
_REG_LOCK = STATE_DIR / "conversations.lock"
CONV_TTL = float(os.environ.get("TELEGRAM_CONV_TTL", "3600"))  # inactivity close (def 1h)


def _state_init() -> None:
    for d in (STATE_DIR, SESS_DIR, INBOX_DIR):
        d.mkdir(parents=True, exist_ok=True)


def _heartbeat(name: str) -> None:
    _state_init()
    (SESS_DIR / f"{name}.json").write_text(json.dumps({"ts": time.time()}), encoding="utf-8")


def _heartbeat_ts(name: str) -> float:
    try:
        return json.loads((SESS_DIR / f"{name}.json").read_text(encoding="utf-8")).get("ts", 0.0)
    except (OSError, ValueError):
        return 0.0


def _live_sessions() -> list[str]:
    if not SESS_DIR.exists():
        return []
    out = []
    now = time.time()
    for f in sorted(SESS_DIR.glob("*.json")):
        try:
            ts = json.loads(f.read_text(encoding="utf-8")).get("ts", 0)
        except (OSError, ValueError):
            continue
        if now - ts <= HEARTBEAT_TTL:
            out.append(f.stem)
    return out


def _enqueue(name: str, text: str) -> None:
    box = INBOX_DIR / name
    box.mkdir(parents=True, exist_ok=True)
    # Monotonic-ish name so dequeue order is FIFO even within the same second.
    seq = f"{time.time():.6f}_{os.getpid()}"
    (box / f"{seq}.txt").write_text(text, encoding="utf-8")


def _dequeue(name: str) -> str | None:
    box = INBOX_DIR / name
    if not box.exists():
        return None
    files = sorted(box.glob("*.txt"))
    if not files:
        return None
    f = files[0]
    try:
        text = f.read_text(encoding="utf-8")
    finally:
        f.unlink(missing_ok=True)
    return text


def _record_msgmap(message_id, session: str) -> None:
    if message_id is None:
        return
    _state_init()
    try:
        data = json.loads(MSGMAP_PATH.read_text(encoding="utf-8")) if MSGMAP_PATH.exists() else {}
    except ValueError:
        data = {}
    data[str(message_id)] = {"session": session, "ts": time.time()}
    # Keep the map bounded: drop entries older than 7 days, cap at 1000.
    cutoff = time.time() - 7 * 86400
    data = {k: v for k, v in data.items() if v.get("ts", 0) >= cutoff}
    if len(data) > 1000:
        for k in sorted(data, key=lambda k: data[k]["ts"])[: len(data) - 1000]:
            del data[k]
    MSGMAP_PATH.write_text(json.dumps(data), encoding="utf-8")


def _msg_session(message_id) -> str | None:
    if message_id is None or not MSGMAP_PATH.exists():
        return None
    try:
        return json.loads(MSGMAP_PATH.read_text(encoding="utf-8")).get(str(message_id), {}).get(
            "session"
        )
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Conversations registry
# ---------------------------------------------------------------------------

def _registry_read() -> dict:
    if not CONVS_PATH.exists():
        return {"next_id": 1, "by_key": {}, "convs": {}}
    try:
        data = json.loads(CONVS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        data.setdefault("next_id", 1)
        data.setdefault("by_key", {})
        data.setdefault("convs", {})
        return data
    except (OSError, ValueError):
        return {"next_id": 1, "by_key": {}, "convs": {}}


def _registry_write(reg: dict) -> None:
    tmp = CONVS_PATH.with_name("conversations.json.tmp")
    tmp.write_text(json.dumps(reg), encoding="utf-8")
    os.replace(str(tmp), str(CONVS_PATH))


def _registry_mutate(fn):
    """Read -> fn(reg) -> write, under an exclusive lock (reuses the broker
    O_CREAT|O_EXCL pattern; a stale lock >30s is force-removed so a crashed
    owner can't deadlock everyone)."""
    _state_init()
    lock = _REG_LOCK
    acquired = False
    for _ in range(100):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > 30:
                    lock.unlink(missing_ok=True)
            except OSError:
                pass
            time.sleep(0.05)
    try:
        reg = _registry_read()
        new = fn(reg)
        if new is not None:
            _registry_write(new)
            reg = new
        return reg
    finally:
        if acquired:
            lock.unlink(missing_ok=True)


def _conv_by_key(key: str) -> dict | None:
    reg = _registry_read()
    cid = reg["by_key"].get(key)
    return reg["convs"].get(str(cid)) if cid is not None else None


def _conv_by_id(cid) -> dict | None:
    return _registry_read()["convs"].get(str(cid))


def _conv_live(reg: dict, c: dict | None) -> bool:
    return bool(c) and c.get("status") == "open" and c["key"] in _live_sessions()


def _register(key: str, name: str | None, context: str | None = None) -> tuple[dict, bool]:
    """Create a new conversation for `key`, or reclaim the existing open one.
    Returns (conv, created). On create, `context` is stored (Claude sets it at
    creation). On reclaim, name/context are updated if a new one is given, else
    kept."""
    created = False

    def m(reg):
        nonlocal created
        cid = reg["by_key"].get(key)
        conv = reg["convs"].get(str(cid)) if cid is not None else None
        if conv is not None and conv.get("status") == "open":
            if name and name != conv.get("name"):
                conv["name"] = name
            if context:
                conv["context"] = context
            conv["last_active"] = time.time()
            created = False
            return reg
        cid = reg["next_id"]
        reg["next_id"] = cid + 1
        reg["convs"][str(cid)] = {
            "id": cid,
            "name": name or key,
            "key": key,
            "created": time.time(),
            "last_active": time.time(),
            "context": context or "",
            "last_output": "",
            "status": "open",
        }
        reg["by_key"][key] = cid
        created = True
        return reg

    reg = _registry_mutate(m)
    return reg["convs"][str(reg["by_key"][key])], created


def _set_context(cid, text: str) -> None:
    def m(reg):
        c = reg["convs"].get(str(cid))
        if c:
            c["context"] = text
        return reg

    _registry_mutate(m)


def _set_last_output(cid, text: str) -> None:
    def m(reg):
        c = reg["convs"].get(str(cid))
        if c:
            c["last_output"] = text
        return reg

    _registry_mutate(m)


def _touch_conv(cid) -> None:
    def m(reg):
        c = reg["convs"].get(str(cid))
        if c:
            c["last_active"] = time.time()
        return reg

    _registry_mutate(m)


def _set_active_id(cid) -> None:
    _state_init()
    ACTIVE_PATH.write_text(str(cid) if cid is not None else "", encoding="utf-8")


def _get_active_id() -> str | None:
    if not ACTIVE_PATH.exists():
        return None
    v = ACTIVE_PATH.read_text(encoding="utf-8").strip()
    return v or None


def _pick_replacement_active(reg: dict, excluding) -> int | None:
    best = None
    for c in reg["convs"].values():
        if c.get("status") != "open" or str(c["id"]) == str(excluding):
            continue
        if not _conv_live(reg, c):
            continue
        if best is None or c.get("last_active", 0) > best.get("last_active", 0):
            best = c
    return best["id"] if best else None


_README_NAMES = {"readme.md", "readme.rst", "readme.txt", "readme.markdown", "readme"}


def _find_nearest_readme(start: str | None = None) -> str | None:
    """Look for a README in `start` (default cwd) ONLY — does NOT walk up parent
    dirs (the user asked it not to). Case-insensitive on the filename. Returns
    its path or None (None => no auto-context, /contexto stays empty)."""
    d = os.path.abspath(start or os.getcwd())
    try:
        entries = os.listdir(d)
    except OSError:
        return None
    for n in entries:
        if os.path.isfile(os.path.join(d, n)) and n.lower() in _README_NAMES:
            return os.path.join(d, n)
    return None


def _derive_context_from_readme(limit: int = 600) -> str:
    """Best-effort automatic context from the nearest README: its leading text,
    cleaned and truncated. Pure stdlib (no summarization) — a fallback so
    /contexto is useful even when no --context was given. Returns '' if none."""
    path = _find_nearest_readme()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as fh:
            raw = fh.read()
    except OSError:
        return ""
    text = re.sub(r"\n{3,}", "\n\n", raw.strip())
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip() + "…"
    return text


def _close_conv(cid, reason: str) -> dict | None:
    """Single close path: mark closed, drop the by_key entry (so a fresh listen
    in that dir gets a NEW id), enqueue STOP to cut the listen flow, and
    auto-switch the active conversation if this one was active."""
    closed = {"box": None}

    def m(reg):
        c = reg["convs"].get(str(cid))
        if not c or c.get("status") == "closed":
            return reg
        c["status"] = "closed"
        c["close_reason"] = reason
        reg["by_key"].pop(c["key"], None)
        closed["box"] = c
        return reg

    _registry_mutate(m)
    c = closed["box"]
    if c is None:
        return None
    _enqueue(c["key"], STOP_TOKEN)  # cut the listen/ask loop (exit 4)
    if str(_get_active_id()) == str(cid):
        repl = _pick_replacement_active(_registry_read(), cid)
        _set_active_id(repl)
    return c


# ---------------------------------------------------------------------------
# Broker plumbing
# ---------------------------------------------------------------------------

def _broker_alive() -> bool:
    if not BROKER_PID.exists():
        return False
    try:
        pid = int(BROKER_PID.read_text(encoding="utf-8").strip())
        os.kill(pid, 0)  # signal 0 = liveness probe
        return True
    except (OSError, ValueError):
        return False


def _broker_enabled() -> bool:
    """Broker mode is the default (plug & play); TELEGRAM_NO_BROKER=1 opts out."""
    return os.environ.get("TELEGRAM_NO_BROKER", "0").strip().lower() not in ("1", "true", "yes")


def _announce_reclaim() -> bool:
    """Echo '↩️ Reanudada' on listen reclaim? Off by default — the user already
    knows the conversation is active until they switch, and listen relaunches
    after every message, so echoing it each time is spam. Opt in with
    TELEGRAM_ANNOUNCE_RECLAIM=1."""
    return os.environ.get("TELEGRAM_ANNOUNCE_RECLAIM", "0").strip().lower() in ("1", "true", "yes")


def _default_session() -> str:
    """Stable per-session key with no user effort: the project directory name.

    One Claude session usually maps to one project dir, so this is stable across
    relaunches and naturally distinct between sessions. Override with --session
    or TELEGRAM_SESSION when two sessions share a directory."""
    return (os.environ.get("TELEGRAM_SESSION") or Path.cwd().name or "default").strip()


def _ensure_broker() -> bool:
    """Start a detached broker if none is alive. Idempotent and race-safe."""
    if _broker_alive():
        return True
    _state_init()
    lock = STATE_DIR / "broker.starting"
    try:
        fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        for _ in range(50):
            if _broker_alive():
                return True
            time.sleep(0.1)
        return _broker_alive()
    try:
        logf = open(STATE_DIR / "broker.log", "ab")
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "broker"],
            stdout=logf,
            stderr=logf,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(50):
            if _broker_alive():
                return True
            time.sleep(0.1)
        return _broker_alive()
    finally:
        lock.unlink(missing_ok=True)


def _call(token: str, method: str, params: dict | None = None, timeout: int = 70):
    url = API.format(token=token, method=method)
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"Telegram API error {exc.code}: {body}")
    except urllib.error.URLError as exc:
        raise SystemExit(f"Could not reach Telegram: {exc}")


def _send(token: str, chat: str, text: str) -> None:
    _call(token, "sendMessage", {"chat_id": chat, "text": text})


def _send_id(token: str, chat: str, text: str, reply_markup: str | None = None):
    """Send a message and return its message_id (for reply->session routing)."""
    params = {"chat_id": chat, "text": text}
    if reply_markup:
        params["reply_markup"] = reply_markup
    res = _call(token, "sendMessage", params)
    return (res.get("result") or {}).get("message_id")


def _latest_offset(token: str) -> int:
    res = _call(token, "getUpdates", {"timeout": 0})
    ups = res.get("result", [])
    return ups[-1]["update_id"] + 1 if ups else 0


# ---------------------------------------------------------------------------
# Conversation-aware send helpers (broker side)
# ---------------------------------------------------------------------------

def _parse_id(s) -> int | None:
    s = (s or "").strip().lstrip("#")
    try:
        return int(s)
    except ValueError:
        return None


def _idle_label(secs: float) -> str:
    secs = int(secs)
    if secs < 120:
        return "reciente"
    m = secs // 60
    if m < 60:
        return f"inactiva {m}m"
    return f"inactiva {m // 60}h{m % 60}m"


def _send_list(token: str, chat: str) -> None:
    """Open conversations as inline buttons — tap one to see its context."""
    reg = _registry_read()
    active = _get_active_id()
    open_convs = [c for c in reg["convs"].values() if c.get("status") == "open"]
    if not open_convs:
        _send(token, chat, "🆓 No hay conversaciones abiertas (libre).")
        return
    open_convs.sort(key=lambda c: c.get("last_active", 0), reverse=True)
    now = time.time()
    keyboard = []
    for c in open_convs:
        is_active = str(c["id"]) == str(active)
        tag = "✅ " if is_active else f"{_idle_label(now - c.get('last_active', now))} · "
        keyboard.append([{"text": f"{tag}#{c['id']} {c['name']}", "callback_data": f"ctx:{c['id']}"}])
    _send_id(token, chat, "📋 Toca una conversación para ver su contexto:",
             json.dumps({"inline_keyboard": keyboard}))


def _conv_digest(c: dict) -> str:
    """One-paragraph digest of a conversation: name + the stored `context`
    (the summary Claude wrote) + Claude's last output, merged into a single
    paragraph. This is the "summary + last output" resume view. It can't be a
    real thread-summary — the bot stores no transcript and has no LLM, so
    `context` is the summary (auto-filled from the README when none was given)."""
    ctx = (c.get("context") or "").strip()
    out = (c.get("last_output") or "").strip()
    segs = [f"#{c['id']} {c['name']}"]
    if ctx:
        segs.append(ctx)
    if out:
        segs.append(f"último output: {out}")
    return " — ".join(segs)


def _select_and_show(token: str, chat: str, cid) -> None:
    """Set `cid` as the active conversation and replay its digest (summary +
    last output in one paragraph) so switching puts you back in context."""
    c = _conv_by_id(cid)
    if not c or c.get("status") != "open":
        _send(token, chat, f"No hay conversación con id {cid} (o está cerrada).")
        return
    _set_active_id(cid)
    _send(token, chat, "✅ " + _conv_digest(c))


def _announce_active_state(token: str, chat: str) -> None:
    """After a close: announce the new active conversation (its digest) or the
    'free' state."""
    aid = _get_active_id()
    c = _conv_by_id(aid) if aid else None
    if c and c.get("status") == "open":
        _send(token, chat, "✅ Activa ahora: " + _conv_digest(c))
    else:
        _send(token, chat, "🆓 Sin conversación activa (libre).")


def _announce_close(token: str, chat: str, c: dict, aid_before=None) -> None:
    reason = c.get("close_reason", "")
    _send(token, chat, f"🗑️ Conversación #{c['id']} «{c['name']}» cerrada (razón: {reason}).")
    # Only announce the (possibly new) active conversation when the close
    # actually changed it. Closing a non-active conversation leaves active
    # untouched, so re-announcing the same one is noise the user asked us to drop.
    if aid_before is None or str(_get_active_id()) != str(aid_before):
        _announce_active_state(token, chat)


def _menu(token: str, chat: str) -> None:
    reg = _registry_read()
    live = [c for c in reg["convs"].values() if _conv_live(reg, c)]
    if not live:
        _send(token, chat, "No hay conversaciones activas ahora mismo.")
        return
    live.sort(key=lambda c: c.get("last_active", 0), reverse=True)
    keyboard = [[{"text": f"#{c['id']} {c['name']}", "callback_data": f"cid:{c['id']}"}] for c in live]
    _send_id(token, chat, "Elige la conversación destino:", json.dumps({"inline_keyboard": keyboard}))


def _close_menu(token: str, chat: str) -> None:
    """Inline button menu to pick a conversation to close."""
    reg = _registry_read()
    active = _get_active_id()
    open_convs = [c for c in reg["convs"].values() if c.get("status") == "open"]
    if not open_convs:
        _send(token, chat, "No hay conversaciones abiertas que cerrar.")
        return
    open_convs.sort(key=lambda c: c.get("last_active", 0), reverse=True)
    keyboard = [
        [{"text": f"🗑 #{c['id']} {c['name']}" + (" ✅" if str(c["id"]) == str(active) else ""),
          "callback_data": f"close:{c['id']}"}]
        for c in open_convs
    ]
    _send_id(token, chat, "Toca la conversación que quieres cerrar:",
             json.dumps({"inline_keyboard": keyboard}))


_STOP_WORDS = {"/stop", "stop", "para", "parar", "detente", "stop listening", "deja de escuchar"}


def _handle_update(token: str, chat: str, allowed: set[str], up: dict) -> None:
    cb = up.get("callback_query")
    if cb:
        sender = str((cb.get("from") or {}).get("id"))
        data = cb.get("data") or ""
        if sender in allowed:
            if data.startswith("cid:"):
                _select_and_show(token, chat, data[4:])
            elif data.startswith("ctx:"):
                c = _conv_by_id(data[4:])
                if c and c.get("status") == "open":
                    ctx = (c.get("context") or "").strip() or "(sin contexto guardado)"
                    _send(token, chat, f"🧾 Contexto #{c['id']} {c['name']}:\n{ctx}")
            elif data.startswith("close:"):
                ccid = _parse_id(data[6:])
                c = _conv_by_id(ccid) if ccid is not None else None
                if c and c.get("status") == "open":
                    aid_before = _get_active_id()
                    _announce_close(token, chat, _close_conv(ccid, "cerrada por el usuario"), aid_before)
        _call(token, "answerCallbackQuery", {"callback_query_id": cb.get("id")})
        return

    msg = up.get("message") or up.get("edited_message")
    if not msg:
        return
    if str(msg.get("chat", {}).get("id")) not in allowed:
        return  # ignore anyone not on the allowlist
    text = (msg.get("text") or "").strip()
    if not text:
        return
    low = text.lower()
    parts = text.split(None, 1)
    head_word = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    # /list  /lista  /conversaciones
    if head_word in ("/list", "/lista", "/conversaciones", "/conv"):
        _send_list(token, chat)
        return

    # /contexto N
    if head_word in ("/contexto", "/context"):
        cid = _parse_id(arg)
        c = _conv_by_id(cid) if cid is not None else None
        if not c:
            _send(token, chat, f"No hay conversación con id {arg or '?'}.")
        else:
            ctx = c.get("context") or "(sin contexto guardado)"
            _send(token, chat, f"🧾 Contexto #{c['id']} {c['name']}:\n{ctx}")
        return

    # /id N  -> switch active + replay last output
    if head_word == "/id":
        cid = _parse_id(arg)
        if cid is None:
            _send(token, chat, "Uso: /id <número>  (ej. /id 2)")
            return
        _select_and_show(token, chat, cid)
        return

    # /close N | /stop N  (no arg -> active)
    if head_word in ("/close", "/cerrar", "/stop"):
        cid = _parse_id(arg)
        if cid is None:
            # No arg -> button menu to pick which conversation to close.
            _close_menu(token, chat)
            return
        c = _conv_by_id(cid)
        if not c or c.get("status") != "open":
            _send(token, chat, f"No hay conversación abierta con id {cid}.")
            return
        _aid_before = _get_active_id()
        _announce_close(token, chat, _close_conv(cid, "cerrada por el usuario"), _aid_before)
        return

    # /sessions  -> inline menu
    if head_word in ("/sessions", "/sesiones", "/s"):
        _menu(token, chat)
        return

    reg = _registry_read()
    live = [c for c in reg["convs"].values() if _conv_live(reg, c)]

    # reply to a tagged message -> its conversation's key
    reply = msg.get("reply_to_message") or {}
    target_key = _msg_session(reply.get("message_id")) if reply else None

    # "#N: rest" or "name: rest" prefix
    if target_key is None and ":" in text:
        phead, rest = text.split(":", 1)
        phead = phead.strip()
        if phead.startswith("#"):
            num = _parse_id(phead[1:])
            c = _conv_by_id(num) if num is not None else None
            if c and c.get("status") == "open":
                target_key = c["key"]
                text = rest.strip()
        else:
            match = next((c for c in live if c.get("name") == phead or c["key"] == phead), None)
            if match:
                target_key = match["key"]
                text = rest.strip()

    is_stop = low in _STOP_WORDS

    target_conv = _conv_by_key(target_key) if target_key else None
    if target_conv and target_conv.get("status") != "open":
        target_conv = None

    # fallback to active / sole live conversation
    if target_conv is None:
        active = _get_active_id()
        ac = _conv_by_id(active) if active else None
        if ac and _conv_live(reg, ac):
            target_conv = ac
        elif len(live) == 1:
            target_conv = live[0]

    if target_conv is None:
        _send(token, chat, "🆓 Sin conversación activa. Usa /id N, #N: …, responde a un mensaje, o /list.")
        return

    cid = target_conv["id"]
    if is_stop:
        _aid_before = _get_active_id()
        _announce_close(token, chat, _close_conv(cid, "detenida por el usuario"), _aid_before)
        return

    _set_active_id(cid)
    _touch_conv(cid)
    _enqueue(target_conv["key"], text)
    _send(token, chat, f"📥 [#{cid} {target_conv['name']}] recibido, trabajando en ello…")


def _reap_inactive(token: str, chat: str) -> None:
    """Close conversations whose listen loop hasn't heartbeated in > CONV_TTL.
    Heartbeat-driven (not 'no user message'), so a quietly-working loop is never
    killed — only ones whose owning process is actually gone."""
    reg = _registry_read()
    now = time.time()
    ttl_desc = "1h" if CONV_TTL >= 3500 else f"{int(CONV_TTL)}s"
    for cid, c in list(reg["convs"].items()):
        if c.get("status") != "open":
            continue
        ts = _heartbeat_ts(c["key"])
        if not ts:
            continue  # never had a listen loop; not a reaping candidate
        if now - ts <= CONV_TTL:
            continue
        _aid_before = _get_active_id()
        closed = _close_conv(int(cid), f"inactividad (>{ttl_desc})")
        if closed:
            _announce_close(token, chat, closed, _aid_before)


def _wait_inbox(name: str, timeout: int) -> int:
    """Session side of broker mode: heartbeat + wait on our local inbox.
    Prints the message on stdout and returns 0; prints "__STOP__" and returns 4
    on a stop sentinel; returns 3 on timeout. Pure local-disk polling — zero
    model tokens while idle."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        _heartbeat(name)
        msg = _dequeue(name)
        if msg is not None:
            if msg == STOP_TOKEN:
                print("__STOP__")
                return 4
            print(msg)
            return 0
        time.sleep(1.0)
    sys.stderr.write("No message within timeout.\n")
    return 3


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_status(token: str, chat: str, allowed: set[str]) -> int:
    ok = bool(token and chat)
    print("configured:", "yes" if ok else "no")
    print("bot token:", "set" if token else "MISSING")
    print("chat id:", "set" if chat else "MISSING")
    print("allowlist:", ", ".join(sorted(allowed)) if allowed else "(none -> only chat id)")
    print("config file:", CONFIG_PATH, "(exists)" if CONFIG_PATH.exists() else "(create it)")
    reg = _registry_read()
    open_convs = [c for c in reg["convs"].values() if c.get("status") == "open"]
    active = _get_active_id()
    print("conversaciones abiertas:", len(open_convs))
    for c in sorted(open_convs, key=lambda x: x["id"]):
        mark = "*" if str(c["id"]) == str(active) else " "
        print(f"  {mark}#{c['id']} {c['name']} (key={c['key']})")
    return 0 if ok else 1


def cmd_chat_id(token: str) -> int:
    res = _call(token, "getUpdates", {"timeout": 0})
    seen: dict[str, str] = {}
    for up in res.get("result", []):
        msg = up.get("message") or up.get("edited_message") or {}
        c = msg.get("chat") or {}
        if c.get("id") is not None:
            label = c.get("username") or c.get("title") or c.get("first_name") or ""
            seen[str(c["id"])] = label
    if not seen:
        print("No recent chats. Send your bot a message first, then retry.")
        return 1
    print("Recent chats (put the id in TELEGRAM_CHAT_ID):")
    for cid, label in seen.items():
        print(f"  {cid}  {label}")
    return 0


def cmd_notify(token: str, chat: str, text: str, session: str | None = None) -> int:
    if session:
        if _broker_enabled():
            _ensure_broker()
            conv = _conv_by_key(session)
            if conv is None or conv.get("status") != "open":
                conv, _ = _register(session, session)
            mid = _send_id(token, chat, f"[#{conv['id']} {conv['name']}] {text}")
            _record_msgmap(mid, session)
            _set_last_output(conv["id"], text)
        else:
            mid = _send_id(token, chat, f"[{session}] {text}")
            _record_msgmap(mid, session)
    else:
        _send(token, chat, text)
    return 0


def cmd_ask(
    token: str, chat: str, allowed: set[str], question: str, timeout: int, session: str | None = None
) -> int:
    if session:
        # Broker mode: send the (tagged) question, then wait on our inbox.
        if not _ensure_broker():
            sys.stderr.write("Could not start the broker.\n")
            return 2
        conv = _conv_by_key(session)
        if conv is None or conv.get("status") != "open":
            conv, _ = _register(session, session, _derive_context_from_readme() or None)
        mid = _send_id(token, chat, f"❓ [#{conv['id']} {conv['name']}] {question}\n\n(Responde a este mensaje.)")
        _record_msgmap(mid, session)
        _set_last_output(conv["id"], question)
        return _wait_inbox(session, timeout)
    offset = _latest_offset(token)
    _send(token, chat, "❓ " + question + "\n\n(Reply to this message; the agent is waiting.)")
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = _call(token, "getUpdates", {"timeout": 50, "offset": offset}, timeout=70)
        for up in res.get("result", []):
            offset = up["update_id"] + 1
            msg = up.get("message") or up.get("edited_message")
            if not msg:
                continue
            sender = str(msg.get("chat", {}).get("id"))
            if sender not in allowed:
                continue
            text = msg.get("text")
            if text:
                print(text.strip())
                _send(token, chat, "✅ Got it, continuing.")
                return 0
    sys.stderr.write("No reply within timeout.\n")
    return 3


def cmd_listen(
    token: str, chat: str, allowed: set[str], timeout: int, session: str | None = None, name: str | None = None, context: str | None = None
) -> int:
    if session:
        # Broker mode: open/reclaim a conversation, announce, wait on inbox.
        if not _ensure_broker():
            sys.stderr.write("Could not start the broker.\n")
            return 2
        # No --context given? Auto-fill from a README in the working dir (no
        # walk-up) so /contexto has something — but only if there's no existing
        # context to preserve. No README here => stays empty.
        if not context:
            existing = _conv_by_key(session)
            if not (existing and existing.get("status") == "open" and (existing.get("context") or "").strip()):
                context = _derive_context_from_readme()
        if not name:
            name = Path.cwd().name  # no --name given -> name = the directory
        conv, created = _register(session, name, context)
        _heartbeat(session)
        if created:
            _send(token, chat, f"🆕 Nueva conversación id: {conv['id']} — {conv['name']}")
            if _get_active_id() is None:
                _set_active_id(conv["id"])  # first conversation auto-activates
            _send_list(token, chat)  # show the open set once, at creation
        elif _announce_reclaim():
            _send(token, chat, f"↩️ Reanudada conversación id: {conv['id']} — {conv['name']}")
        # On a plain reclaim: stay silent — the user already knows this
        # conversation is active until they switch, and listen relaunches after
        # every message, so echoing "↩️ Reanudada" + the list each time is spam.
        # Their next message is ack'd by the broker ("📥 … recibido").
        return _wait_inbox(session, timeout)
    offset = _latest_offset(token)
    deadline = time.time() + timeout
    while time.time() < deadline:
        poll = max(1, min(50, int(deadline - time.time())))
        res = _call(token, "getUpdates", {"timeout": poll, "offset": offset}, timeout=poll + 20)
        for up in res.get("result", []):
            offset = up["update_id"] + 1
            msg = up.get("message") or up.get("edited_message")
            if not msg:
                continue
            if str(msg.get("chat", {}).get("id")) not in allowed:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue
            if text.lower() in _STOP_WORDS:
                _send(token, chat, "🛑 Listener detenido.")
                print("__STOP__")
                return 4
            _send(token, chat, "📥 Recibido, trabajando en ello…")
            print(text)
            return 0
    sys.stderr.write("No message within timeout.\n")
    return 3


def cmd_broker(token: str, chat: str, allowed: set[str]) -> int:
    """Single consumer of getUpdates that routes messages to conversation
    inboxes and reaps inactive conversations."""
    if _broker_alive():
        sys.stderr.write("A broker is already running.\n")
        return 1
    _state_init()
    BROKER_PID.write_text(str(os.getpid()), encoding="utf-8")
    idle_shutdown = float(os.environ.get("TELEGRAM_BROKER_IDLE", "900"))
    last_active = time.time()
    try:
        offset = _latest_offset(token)
        while True:
            res = _call(
                token,
                "getUpdates",
                {"timeout": 50, "offset": offset, "allowed_updates": '["message","callback_query"]'},
                timeout=70,
            )
            for up in res.get("result", []):
                offset = up["update_id"] + 1
                _handle_update(token, chat, allowed, up)
            _reap_inactive(token, chat)
            if _live_sessions():
                last_active = time.time()
            elif time.time() - last_active > idle_shutdown:
                break
    finally:
        BROKER_PID.unlink(missing_ok=True)
    return 0


def cmd_test(token: str, chat: str, allowed: set[str]) -> int:
    _send(token, chat, "🔧 telegram-bridge test: progress messages work.")
    print("Sent a test notification. Now asking a confirmation question…")
    rc = cmd_ask(
        token,
        chat,
        allowed,
        "telegram-bridge test — reply anything to confirm two-way works.",
        timeout=300,
    )
    if rc == 0:
        print("Two-way OK ✅ (notify + ask both work).")
    else:
        print("Did not receive a reply within 5 min. Notify works; check that you replied from an allow-listed chat.")
    return rc


def main(argv: list[str]) -> int:
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 2
    cmd = argv[0]
    token, chat, allowed = _load_config()

    if cmd == "status":
        return cmd_status(token, chat, allowed)
    if cmd == "chat-id":
        if not token:
            sys.stderr.write("Missing TELEGRAM_BOT_TOKEN.\n")
            return 2
        return cmd_chat_id(token)

    if not token or not chat:
        sys.stderr.write(
            "Not configured: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in "
            f"{CONFIG_PATH} (or OS env). See the skill's SKILL.md / README.\n"
        )
        return 2

    def _pop(args: list[str], flag: str) -> tuple[str | None, list[str]]:
        if flag in args:
            i = args.index(flag)
            return args[i + 1], args[:i] + args[i + 2 :]
        return None, args

    # Broker mode is the default: when enabled and no explicit --session is
    # given, derive a stable key from the project dir so it's plug & play.
    def _eff_session(explicit: str | None) -> str | None:
        if explicit:
            return explicit
        return _default_session() if _broker_enabled() else None

    if cmd == "notify":
        args = argv[1:]
        session, args = _pop(args, "--session")
        if not args:
            sys.stderr.write("Usage: telegram.py notify <text> [--session NAME]\n")
            return 2
        return cmd_notify(token, chat, " ".join(args), _eff_session(session))

    if cmd == "ask":
        args = argv[1:]
        session, args = _pop(args, "--session")
        to, args = _pop(args, "--timeout")
        timeout = int(to) if to else int(os.environ.get("TELEGRAM_ASK_TIMEOUT", "21600"))
        if not args:
            sys.stderr.write("Usage: telegram.py ask <question> [--timeout N] [--session NAME]\n")
            return 2
        return cmd_ask(token, chat, allowed, " ".join(args), timeout, _eff_session(session))

    if cmd == "listen":
        args = argv[1:]
        session, args = _pop(args, "--session")
        name, args = _pop(args, "--name")
        context, args = _pop(args, "--context")
        to, args = _pop(args, "--timeout")
        timeout = int(to) if to else int(os.environ.get("TELEGRAM_LISTEN_TIMEOUT", "21600"))
        return cmd_listen(token, chat, allowed, timeout, _eff_session(session), name, context)

    if cmd == "set-context":
        args = argv[1:]
        session, args = _pop(args, "--session")
        if not args:
            sys.stderr.write("Usage: telegram.py set-context <text> [--session NAME]\n")
            return 2
        key = _eff_session(session)
        if not key:
            sys.stderr.write("set-context requiere modo broker (multi-conversación).\n")
            return 2
        conv = _conv_by_key(key)
        if conv is None or conv.get("status") != "open":
            conv, _ = _register(key, key)
        _set_context(conv["id"], " ".join(args))
        print(f"Contexto guardado para #{conv['id']} {conv['name']}.")
        return 0

    if cmd == "close":
        args = argv[1:]
        session, args = _pop(args, "--session")
        key = _eff_session(session)
        conv = _conv_by_key(key) if key else None
        if conv is None or conv.get("status") != "open":
            print("No hay conversación abierta para esta sesión.")
            return 0
        closed = _close_conv(conv["id"], "cerrada por Claude (terminada)")
        if closed:
            _send(token, chat, f"✅ Conversación #{closed['id']} «{closed['name']}» terminada.")
        return 0

    if cmd == "broker":
        return cmd_broker(token, chat, allowed)

    if cmd == "broker-stop":
        if not _broker_alive():
            print("No broker running.")
            return 0
        import signal

        os.kill(int(BROKER_PID.read_text().strip()), signal.SIGTERM)
        print("Broker stopped.")
        return 0

    if cmd in ("sessions", "conversations"):
        reg = _registry_read()
        active = _get_active_id()
        rows = []
        for c in sorted(reg["convs"].values(), key=lambda x: x["id"]):
            mark = "✅" if str(c["id"]) == str(active) else "  "
            rows.append(f"{mark} #{c['id']} {c['name']} [{c['status']}]")
        print("\n".join(rows) or "(sin conversaciones)")
        return 0

    if cmd == "test":
        return cmd_test(token, chat, allowed)

    sys.stderr.write(f"Unknown command: {cmd}\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
