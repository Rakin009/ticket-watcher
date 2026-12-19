#!/usr/bin/env python3
"""
STAR Cineplex ticket watcher -> Telegram  (multi-movie, menu-driven)

HOW YOU USE IT (in your Telegram bot chat)
------------------------------------------
  /watch   pick a DATE -> a MOVIE -> one or more HALLS (branches) with buttons
  /list    see your active watches
  /remove  delete a watch
  /help    show this help

For every watch the bot alerts you when:
  🆕 a show is added for that movie / date / branch  (tickets just opened)
  🎟 a sold-out show gets seats back                  (cancellations, released holds)
A watch for a specific date ends by itself after that date.

WHERE THE DATA COMES FROM
-------------------------
starcineplex.com loads everything from a public JSON API (no login needed):
  GET /catalog/api/movies?listing=active&orgId=<org>  now showing + coming soon
  GET /catalog/api/movies?orgId=<org>                 full catalogue (for search)
  GET /catalog/api/movies/<slug>                      one movie (its "id")
  GET /catalog/api/venues                             branches (id, slug, name)
  GET /catalog/api/halls                              halls (id, name)
  GET /inventory/api/shows?movieId=<id>               all shows of a movie:
        venueId, hallId, date, time, format, status, availableSeats, priceRange

WHERE YOUR WATCHES ARE STORED
-----------------------------
In a message the bot pins in your chat (📌). The PC copy and the cloud copy
(GitHub Actions) both read it, so they always share the same list.
Please don't pin other messages in the bot chat.

TWO COPIES, NO DUPLICATES
-------------------------
The PC copy writes a timestamp into the bot's short description every few
minutes. The cloud copy (WATCHER_MODE=cloud) sees it and stays quiet while the
PC copy is alive; it still keeps its records up to date.

USAGE
-----
  python watcher.py --test                 # send a test message, then exit
  python watcher.py                        # one check (used by GitHub Actions)
  python watcher.py --loop --interval 120  # PC: keep running
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import logging
import os
import secrets
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# ───────────────────────── CONFIG ─────────────────────────
DEFAULT_INTERVAL = 120          # seconds between ticket checks on the PC
MIN_INTERVAL = 90               # never check the site faster than this
DATE_CHOICES_DAYS = 14          # how many days the date menu offers
SEAT_ALERT_COOLDOWN_MIN = 10    # per show, don't repeat "seats back" within N min
FAILS_BEFORE_WARNING = 3
HEARTBEAT_EVERY_MIN = 10
PC_ALIVE_WINDOW_MIN = 25
# The watch you had before menus existed; added once if you have no watches yet.
SEED_WATCH = {"slug": "avengers-doomsday", "title": "Avengers: Doomsday",
              "date": None, "branches": ["sks-tower", "centrepoint-uttara"]}
# ──────────────────────────────────────────────────────────

API = "https://api.kichole.com"
ORG = "0ab00001-0000-0000-0000-000000000001"     # STAR Cineplex's id on that API
SITE = "https://starcineplex.com"
TZ = ZoneInfo("Asia/Dhaka")
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
LOG_FILE = HERE / "watcher.log"
PIN_MARK = "📌 My ticket watches"
DATA_TAG = "#data:"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json",
    "Origin": SITE,
    "Referer": SITE + "/",
}


# ───────────────────────── setup ─────────────────────────
def load_dotenv(path: Path = HERE / ".env") -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


class DhakaFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, TZ).strftime("%Y-%m-%d %H:%M:%S")


def setup_logging() -> logging.Logger:
    lg = logging.getLogger("watcher")
    lg.setLevel(logging.INFO)
    fmt = DhakaFormatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
    if sys.stdout:  # no console when running hidden with pythonw
        handlers.append(logging.StreamHandler(sys.stdout))
    for h in handlers:
        h.setFormatter(fmt)
        lg.addHandler(h)
    return lg


log = setup_logging()
MODE = os.environ.get("WATCHER_MODE", "pc").lower()
QUIET = False   # cloud copy: True while the PC copy is alive


def today_date():
    return datetime.now(TZ).date()


def today_str() -> str:
    return today_date().isoformat()


# ───────────────────────── cinema API ─────────────────────────
session = requests.Session()
session.headers.update(HEADERS)
_cache: dict = {}


def get_json(path: str, params: dict | None = None, retries: int = 3):
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(API + path, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            log.warning("GET %s failed (attempt %d/%d): %s", path, attempt, retries, e)
            time.sleep(2 ** attempt)
    raise RuntimeError(f"GET {path} failed after {retries} tries: {last}")


def as_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", "data", "results"):
            if isinstance(data.get(k), list):
                return data[k]
    raise ValueError(f"Unexpected API shape: {str(data)[:200]}")


def text_of(v) -> str:
    if isinstance(v, dict):
        return v.get("en") or next(iter(v.values()), "")
    return str(v or "")


def cached(key: str, ttl: int, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (time.time(), val)
    return val


def venues() -> dict:
    """slug -> {"id", "name"}"""
    return cached("venues", 3600, lambda: {
        v["slug"]: {"id": v["id"], "name": text_of(v.get("name"))}
        for v in as_list(get_json("/catalog/api/venues")) if v.get("slug")})


def halls() -> dict:
    return cached("halls", 3600, lambda: {
        h["id"]: text_of(h.get("name")) for h in as_list(get_json("/catalog/api/halls"))})


def movie_menu() -> list:
    """Now showing + coming soon, as [(slug, title), ...]."""
    return cached("menu", 600, lambda: [
        (m["slug"], text_of(m.get("title"))) for m in
        as_list(get_json("/catalog/api/movies", {"listing": "active", "orgId": ORG}))])


def movie_catalogue() -> list:
    return cached("catalogue", 1800, lambda: [
        (m["slug"], text_of(m.get("title"))) for m in
        as_list(get_json("/catalog/api/movies", {"orgId": ORG}))])


def movie_id(slug: str, state: dict) -> str:
    ids = state.setdefault("movie_ids", {})
    if slug not in ids:
        ids[slug] = get_json(f"/catalog/api/movies/{slug}")["id"]
    return ids[slug]


def selling_shows(slug: str, state: dict) -> list:
    mid = movie_id(slug, state)
    today = today_str()
    shows = [s for s in as_list(get_json("/inventory/api/shows", {"movieId": mid}))
             if s.get("status") == "Selling" and s.get("date", "") >= today]
    shows.sort(key=lambda s: (s["date"], s["time"]))
    return shows


def matching(watch: dict, shows: list) -> list:
    vids = {venues()[b]["id"] for b in watch["branches"] if b in venues()}
    return [s for s in shows if s.get("venueId") in vids
            and (watch.get("date") is None or s.get("date") == watch["date"])]


# ───────────────────────── Telegram ─────────────────────────
def tg(method: str, **params):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    timeout = params.get("timeout", 0) + 20
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params, timeout=timeout)
    data = r.json()
    if not data.get("ok"):
        log.warning("Telegram %s failed: %s", method, data.get("description"))
    return data


def chat_id() -> str:
    return os.environ.get("TELEGRAM_CHAT_ID", "")


def kb(rows):
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


def send(text: str, markup=None, force: bool = False):
    """Send a message. In the cloud copy, alerts are held back while the PC copy runs."""
    if QUIET and not force:
        log.info("PC copy is on, so the cloud copy stays quiet (not sent).")
        return None
    p = {"chat_id": chat_id(), "text": text, "parse_mode": "HTML",
         "disable_web_page_preview": True}
    if markup:
        p["reply_markup"] = markup
    res = tg("sendMessage", **p)
    return res.get("result")


def edit(message_id: int, text: str, markup=None):
    p = {"chat_id": chat_id(), "message_id": message_id, "text": text,
         "parse_mode": "HTML", "disable_web_page_preview": True}
    if markup:
        p["reply_markup"] = markup
    tg("editMessageText", **p)


def ensure_chat_id() -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token or "PASTE" in token.upper():
        log.error("Open .env in Notepad and paste your bot token after TELEGRAM_BOT_TOKEN=")
        sys.exit(1)
    chat = chat_id()
    if chat and chat.lstrip("-").isdigit():
        return
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
    ids = [u[k]["chat"]["id"] for u in r.get("result", [])
           for k in ("message", "my_chat_member") if k in u]
    if not ids:
        log.error("No chat found. Open your bot in Telegram, press START (or send 'hi'), then run again.")
        sys.exit(1)
    chat = str(ids[-1])
    os.environ["TELEGRAM_CHAT_ID"] = chat
    env = HERE / ".env"
    lines = [l for l in env.read_text(encoding="utf-8").splitlines()
             if not l.strip().startswith("TELEGRAM_CHAT_ID")] if env.exists() else []
    lines.append(f"TELEGRAM_CHAT_ID={chat}")
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Found your chat ID (%s) and saved it to .env.", chat)


# ───────────────────────── PC <-> cloud handover ─────────────────────────
def pc_heartbeat(state: dict) -> None:
    if time.time() - state.get("last_heartbeat", 0) < HEARTBEAT_EVERY_MIN * 60:
        return
    now = int(time.time())
    stamp = datetime.now(TZ).strftime("%d %b %H:%M")
    res = tg("setMyShortDescription",
             short_description=f"Ticket watcher running on PC · last check {stamp} [hb:{now}]")
    if res.get("ok"):
        state["last_heartbeat"] = now


def pc_is_alive() -> bool:
    try:
        desc = tg("getMyShortDescription").get("result", {}).get("short_description", "")
        hb = int(desc.split("[hb:")[1].split("]")[0])
    except (requests.RequestException, IndexError, ValueError):
        return False
    return time.time() - hb < PC_ALIVE_WINDOW_MIN * 60


# ───────────────────────── watch list (pinned message) ─────────────────────────
def fmt_date(iso: str | None) -> str:
    if not iso:
        return "Any date"
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%a %d %b")


def branch_names(slugs: list) -> str:
    v = venues()
    if set(slugs) >= set(v):
        return "All branches"
    return ", ".join(v.get(s, {"name": s})["name"] for s in slugs)


def describe(w: dict) -> str:
    return (f"🎬 <b>{html.escape(w['title'])}</b>\n"
            f"     📅 {fmt_date(w.get('date'))} · 🏢 {html.escape(branch_names(w['branches']))}")


def load_watches() -> tuple[list, int | None]:
    """Returns (watches, pinned_message_id). Raises on Telegram errors."""
    res = tg("getChat", chat_id=chat_id())
    if not res.get("ok"):
        raise RuntimeError(f"getChat failed: {res.get('description')}")
    pin = res["result"].get("pinned_message") or {}
    text = pin.get("text", "")
    if not text.startswith(PIN_MARK) or DATA_TAG not in text:
        return [], None
    raw = text.split(DATA_TAG, 1)[1].strip()
    try:
        watches = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, json.JSONDecodeError):
        log.error("Pinned watch list is unreadable; leaving it alone.")
        return [], pin.get("message_id")
    return watches, pin.get("message_id")


def save_watches(watches: list, pinned_id: int | None) -> int | None:
    body = "\n\n".join(f"{i}. {describe(w)}" for i, w in enumerate(watches, 1)) or "No watches yet. Send /watch."
    data = base64.urlsafe_b64encode(json.dumps(watches, separators=(",", ":")).encode()).decode().rstrip("=")
    text = (f"{PIN_MARK}\n\n{body}\n\n<i>Managed by the bot. Use /watch, /list, /remove.</i>\n"
            f"<tg-spoiler>{DATA_TAG}{data}</tg-spoiler>")
    if pinned_id:
        res = tg("editMessageText", chat_id=chat_id(), message_id=pinned_id, text=text,
                 parse_mode="HTML", disable_web_page_preview=True)
        if res.get("ok") or "not modified" in str(res.get("description", "")):
            return pinned_id
    msg = send(text, force=True)
    if msg:
        tg("pinChatMessage", chat_id=chat_id(), message_id=msg["message_id"],
           disable_notification=True)
        return msg["message_id"]
    return None


# ───────────────────────── /watch wizard ─────────────────────────
def date_keyboard():
    start = today_date()
    days = [start + timedelta(days=i) for i in range(DATE_CHOICES_DAYS)]
    labels = [("Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime("%a %d %b"),
               "d:" + d.isoformat()) for i, d in enumerate(days)]
    rows = [labels[i:i + 3] for i in range(0, len(labels), 3)]
    rows.append([("📆 Any date", "d:any"), ("❌ Cancel", "x")])
    return kb(rows)


def movie_keyboard(options: list):
    rows = [[(t[:40], f"m:{i}")] for i, (_, t) in enumerate(options)]
    rows.append([("🔎 Search another movie", "s"), ("❌ Cancel", "x")])
    return kb(rows)


def branch_keyboard(chosen: list):
    v = venues()
    items = [(("✅ " if s in chosen else "▫️ ") + info["name"], f"b:{s}") for s, info in v.items()]
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append([("🏙 All branches", "b:*"), ("💾 Save watch", "ok")])
    rows.append([("❌ Cancel", "x")])
    return kb(rows)


def parse_date(text: str) -> str | None:
    text = text.strip()
    today = today_date()
    year = today.year
    for fmt in ("%Y-%m-%d", "%d %b", "%d %B", "%d/%m", "%d-%m", "%b %d", "%B %d"):
        try:
            d = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if "%Y" not in fmt:
            d = d.replace(year=year)
            if d.date() < today:
                d = d.replace(year=year + 1)
        return d.strftime("%Y-%m-%d")
    return None


def start_wizard(state: dict) -> None:
    msg = send("📅 <b>Step 1 of 3 — which date do you want tickets for?</b>\n"
               "Tap a day, or type a date like <code>25 Dec</code>.", date_keyboard(), force=True)
    state["wizard"] = {"step": "date", "msg": msg and msg["message_id"]}


def show_movie_step(state: dict, options: list, note: str = "") -> None:
    wz = state["wizard"]
    wz.update(step="movie", options=options)
    edit(wz["msg"], f"🎬 <b>Step 2 of 3 — which movie?</b>\n📅 {fmt_date(wz.get('date'))}\n{note}",
         movie_keyboard(options))


def show_branch_step(state: dict) -> None:
    wz = state["wizard"]
    wz["step"] = "branch"
    wz.setdefault("branches", [])
    edit(wz["msg"], f"🏢 <b>Step 3 of 3 — which hall(s)?</b>\n🎬 {html.escape(wz['title'])}\n"
                    f"📅 {fmt_date(wz.get('date'))}\nTap one or more, then <b>Save watch</b>.",
         branch_keyboard(wz["branches"]))


def finish_wizard(state: dict) -> None:
    wz = state.pop("wizard")
    watch = {"id": secrets.token_hex(3), "slug": wz["slug"], "title": wz["title"],
             "date": wz.get("date"), "branches": wz["branches"]}
    watches, pid = load_watches()
    watches.append(watch)
    state["pinned_id"] = save_watches(watches, pid)
    # Show what is already on sale, and remember it so only changes alert later.
    try:
        found = matching(watch, selling_shows(watch["slug"], state))
    except Exception as e:  # noqa: BLE001
        log.warning("Couldn't load shows for the new watch: %s", e)
        found = []
    record_baseline(state, watch, found)
    lines = [f"✅ <b>Watch saved</b>\n{describe(watch)}\n"]
    if found:
        lines.append("<b>Already listed right now:</b>")
        lines += [fmt_show(s) for s in found[:25]]
        lines.append("\nI'll tell you about new shows and any seats that come back.")
    else:
        lines.append("No shows listed for this yet. I'll message you the moment tickets open.")
    lines.append(f"\n🔗 {SITE}/movies/{watch['slug']}")
    edit(wz["msg"], "\n".join(lines))


def handle_text(state: dict, text: str) -> None:
    cmd = text.strip().split()[0].lower().split("@")[0] if text.strip() else ""
    if cmd in ("/start", "/help"):
        send(HELP_TEXT, force=True)
    elif cmd == "/watch":
        start_wizard(state)
    elif cmd == "/list":
        watches, _ = load_watches()
        if not watches:
            send("You have no watches. Send /watch to add one.", force=True)
        else:
            send("<b>Your watches</b>\n\n" + "\n\n".join(
                f"{i}. {describe(w)}" for i, w in enumerate(watches, 1)), force=True)
    elif cmd == "/remove":
        watches, _ = load_watches()
        if not watches:
            send("You have no watches to remove.", force=True)
        else:
            rows = [[(f"🗑 {i}. {w['title'][:24]} · {fmt_date(w.get('date'))}", f"r:{w['id']}")]
                    for i, w in enumerate(watches, 1)]
            rows.append([("❌ Cancel", "x")])
            send("Which watch should I remove?", kb(rows), force=True)
    elif state.get("wizard", {}).get("step") == "date":
        d = parse_date(text)
        if not d:
            send("I couldn't read that date. Try <code>25 Dec</code> or <code>2026-12-25</code>.", force=True)
            return
        state["wizard"]["date"] = d
        show_movie_step(state, movie_menu())
    elif state.get("wizard", {}).get("step") == "search":
        q = text.strip().lower()
        hits = [m for m in movie_catalogue() if q in m[1].lower() or q in m[0]][:10]
        show_movie_step(state, hits or movie_menu(),
                        "" if hits else f"\nNo movie matched “{html.escape(text)}”. Pick one or search again.")
    else:
        send("Send /watch to add a watch, /list to see them, or /remove to delete one.", force=True)


def handle_button(state: dict, data: str, message_id: int) -> None:
    wz = state.get("wizard")
    if data == "x":
        state.pop("wizard", None)
        edit(message_id, "Cancelled.")
        return
    if data.startswith("r:"):
        watches, pid = load_watches()
        keep = [w for w in watches if w["id"] != data[2:]]
        gone = [w for w in watches if w["id"] == data[2:]]
        state["pinned_id"] = save_watches(keep, pid)
        state.get("watch_state", {}).pop(data[2:], None)
        edit(message_id, f"🗑 Removed:\n{describe(gone[0])}" if gone else "That watch was already gone.")
        return
    if not wz or wz.get("msg") != message_id:
        edit(message_id, "This menu has expired. Send /watch to start again.")
        return
    if data.startswith("d:"):
        wz["date"] = None if data == "d:any" else data[2:]
        show_movie_step(state, movie_menu())
    elif data == "s":
        wz["step"] = "search"
        edit(message_id, "🔎 Type part of the movie's name (e.g. <code>manusher</code>).")
    elif data.startswith("m:"):
        slug, title = wz["options"][int(data[2:])]
        wz.update(slug=slug, title=title)
        show_branch_step(state)
    elif data.startswith("b:"):
        b = data[2:]
        if b == "*":
            wz["branches"] = list(venues())
        elif b in wz["branches"]:
            wz["branches"].remove(b)
        else:
            wz["branches"].append(b)
        show_branch_step(state)
    elif data == "ok":
        if not wz.get("branches"):
            tg("answerCallbackQuery", callback_query_id=state.get("_cbq"),
               text="Pick at least one hall first.", show_alert=True)
            return
        finish_wizard(state)


HELP_TEXT = ("🎬 <b>STAR Cineplex ticket watcher</b>\n\n"
             "/watch — pick a date, a movie and hall(s) to watch\n"
             "/list — your active watches\n"
             "/remove — delete a watch\n\n"
             "I message you when new shows open or sold-out shows get seats back.")


def process_updates(state: dict, wait_seconds: int = 0) -> None:
    """Handle your taps and commands. Only messages from your own chat are obeyed."""
    res = tg("getUpdates", offset=state.get("update_offset", 0), timeout=wait_seconds,
             allowed_updates=["message", "callback_query"])
    for u in res.get("result", []):
        state["update_offset"] = u["update_id"] + 1
        try:
            if "message" in u:
                m = u["message"]
                if str(m["chat"]["id"]) == chat_id() and "text" in m:
                    handle_text(state, m["text"])
            elif "callback_query" in u:
                q = u["callback_query"]
                if str(q["message"]["chat"]["id"]) == chat_id():
                    state["_cbq"] = q["id"]
                    handle_button(state, q.get("data", ""), q["message"]["message_id"])
                tg("answerCallbackQuery", callback_query_id=q["id"])
        except Exception as e:  # noqa: BLE001 - one bad tap must not stop the bot
            log.exception("Couldn't handle an update: %s", e)
            send("Sorry, something went wrong with that. Try /watch again.", force=True)
        save_state(state)


# ───────────────────────── alerts ─────────────────────────
def fmt_time(hhmm: str) -> str:
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")


def fmt_show(s: dict) -> str:
    hall = halls().get(s.get("hallId"), "Hall")
    vname = next((v["name"] for v in venues().values() if v["id"] == s.get("venueId")), "")
    price = (s.get("priceRange") or {}).get("minPaisa")
    price_txt = f" · from ৳{price // 100:,}" if price else ""
    seats = s.get("availableSeats", 0)
    seats_txt = "SOLD OUT" if seats <= 0 else f"{seats} seat{'s' if seats != 1 else ''} left"
    short = vname.split(",")[0]
    return (f"{fmt_date(s['date'])} · {fmt_time(s['time'])} · {s.get('format', '')} · "
            f"{html.escape(short)} {html.escape(hall)}{price_txt} · <b>{seats_txt}</b>")


def record_baseline(state: dict, watch: dict, shows: list) -> None:
    state.setdefault("watch_state", {})[watch["id"]] = {
        "shows": {s["id"]: {"seats": s.get("availableSeats", 0), "last_seat_alert": 0} for s in shows}}


def check_watches(state: dict, watches: list) -> list:
    """Check every watch; returns the watches that are still active."""
    today = today_str()
    active = []
    by_movie: dict[str, list] = {}
    for w in watches:
        if w.get("date") and w["date"] < today:
            send(f"⌛ Watch ended (date passed):\n{describe(w)}")
            state.get("watch_state", {}).pop(w["id"], None)
            continue
        active.append(w)
        by_movie.setdefault(w["slug"], []).append(w)

    now = time.time()
    for slug, ws in by_movie.items():
        shows = selling_shows(slug, state)
        for w in ws:
            found = matching(w, shows)
            ws_state = state.setdefault("watch_state", {}).get(w["id"])
            if ws_state is None:          # first time this copy sees the watch
                record_baseline(state, w, found)
                continue
            known = ws_state["shows"]
            lines = []
            for s in found:
                seats = s.get("availableSeats", 0)
                prev = known.get(s["id"])
                if prev is None:
                    lines.append("🆕 " + fmt_show(s))
                    known[s["id"]] = {"seats": seats, "last_seat_alert": now if seats > 0 else 0}
                    continue
                if (prev["seats"] <= 0 < seats
                        and now - prev.get("last_seat_alert", 0) > SEAT_ALERT_COOLDOWN_MIN * 60):
                    lines.append("🎟 Seats back: " + fmt_show(s))
                    prev["last_seat_alert"] = now
                prev["seats"] = seats
            live = {s["id"] for s in found}
            for sid in list(known):
                if sid not in live:
                    del known[sid]
            if lines:
                send(f"🎬 <b>{html.escape(w['title'])}</b> — tickets update\n"
                     f"📅 {fmt_date(w.get('date'))} · 🏢 {html.escape(branch_names(w['branches']))}\n\n"
                     + "\n".join(lines[:40]) + f"\n\n🔗 Book now: {SITE}/movies/{slug}")
                log.info("Alert sent for %s (%d lines).", w["title"], len(lines))
    return active


# ───────────────────────── state ─────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if s.get("version") == 2:
                return s
            # older single-movie version: keep only what still applies
            return {"version": 2, "last_heartbeat": s.get("last_heartbeat", 0)}
        except json.JSONDecodeError:
            log.warning("state.json was corrupt; starting fresh.")
    return {"version": 2}


def save_state(state: dict) -> None:
    clean = {k: v for k, v in state.items() if not k.startswith("_")}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(clean, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


def one_check(state: dict) -> None:
    try:
        watches, pid = load_watches()
        if not watches and not state.get("seeded"):
            state["seeded"] = True
            if MODE != "cloud":
                seed = dict(SEED_WATCH, id=secrets.token_hex(3))
                watches = [seed]
                pid = state["pinned_id"] = save_watches(watches, pid)
                send("👋 <b>New: watch any movie, any date, any hall.</b>\n"
                     "I kept your current watch (below). Send /watch to add more, "
                     "/remove to delete one.\n\n" + describe(seed), force=True)
        active = check_watches(state, watches)
        if len(active) != len(watches):
            state["pinned_id"] = save_watches(active, pid)
    except Exception as e:  # noqa: BLE001
        state["fail_count"] = state.get("fail_count", 0) + 1
        log.error("Check failed (%d in a row): %s", state["fail_count"], e)
        if state["fail_count"] >= FAILS_BEFORE_WARNING and not state.get("warned_broken"):
            send("⚠️ <b>Ticket watcher may be broken</b>\n"
                 f"{FAILS_BEFORE_WARNING} checks in a row failed.\n"
                 f"<code>{html.escape(str(e))[:300]}</code>")
            state["warned_broken"] = not QUIET
        return
    if state.get("warned_broken"):
        send("✅ Ticket watcher is working again.")
    state["fail_count"], state["warned_broken"] = 0, False
    log.info("Checked %d watch(es).", len(watches))


# ───────────────────────── main ─────────────────────────
def main() -> None:
    global QUIET
    load_dotenv()
    ap = argparse.ArgumentParser(description="STAR Cineplex ticket watcher")
    ap.add_argument("--test", action="store_true", help="send a test message and exit")
    ap.add_argument("--loop", action="store_true", help="keep running (PC)")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    args = ap.parse_args()
    ensure_chat_id()

    if args.test:
        send("✅ Test from your STAR Cineplex ticket watcher. Notifications work!", force=True)
        log.info("Test message sent (check Telegram).")
        return

    state = load_state()
    tg("setMyCommands", commands=[
        {"command": "watch", "description": "Watch a movie: date → movie → hall"},
        {"command": "list", "description": "Show my watches"},
        {"command": "remove", "description": "Delete a watch"},
        {"command": "help", "description": "How this bot works"}])

    if MODE == "cloud":
        QUIET = pc_is_alive()
        log.info("Cloud run. PC copy alive: %s", QUIET)
        if not QUIET:
            process_updates(state)       # answer your taps while the PC is off
        one_check(state)
        save_state(state)
        return

    interval = max(args.interval, MIN_INTERVAL)
    while True:
        pc_heartbeat(state)
        one_check(state)
        save_state(state)
        if not args.loop:
            process_updates(state)
            save_state(state)
            break
        next_check = time.time() + interval
        while time.time() < next_check:  # listen for your taps between checks
            try:
                process_updates(state, wait_seconds=min(25, max(1, int(next_check - time.time()))))
            except requests.RequestException as e:
                log.warning("Telegram unreachable: %s", e)
                time.sleep(10)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Stopped.")
