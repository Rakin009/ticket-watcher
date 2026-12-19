#!/usr/bin/env python3
"""
STAR Cineplex ticket watcher -> Telegram (and optionally Discord)

WHAT I FOUND WHEN INSPECTING THE SITE (17 Dec 2026)
---------------------------------------------------
* starcineplex.com is a Next.js front end. The showtimes are NOT in the HTML;
  the browser loads them from a public JSON API at https://api.kichole.com
  (no login or token needed for reading):

    GET /catalog/api/movies/<slug>          -> movie info, incl. "id"
    GET /catalog/api/venues                 -> branches: id, slug, name.en
    GET /catalog/api/halls                  -> halls:    id, venueId, name
    GET /inventory/api/shows?movieId=<id>   -> every show of that movie:
          id, venueId, hallId, date "YYYY-MM-DD", time "HH:MM" (24h),
          format "2D"/"3D", status "Selling"/"Cancelled",
          availableSeats, totalSeats, priceRange.minPaisa (৳ x 100)

* Branch slugs:  SKS Tower, Mohakhali   -> "sks-tower"
                 Centrepoint, Uttara    -> "centrepoint-uttara"
* Movie slug:    "avengers-doomsday"

  Branch and movie IDs are looked up from these slugs on every run, so if
  the site changes an ID the script still works.

WHAT IT ALERTS ON
-----------------
1. NEW SHOW   - a show appears at a watched branch that wasn't there before
                (first tickets, new dates, extra shows).
2. SEATS BACK - a show that was sold out (0 seats) has seats again
                (cancellations / unpaid holds being released).
3. BROKEN     - the API failed 3 runs in a row (site changed or is down).
On the very first run it sends one summary of everything currently listed.

USAGE
-----
  python watcher.py --test                 # send a test message, then exit
  python watcher.py                        # check once (used by GitHub Actions)
  python watcher.py --loop --interval 120  # keep checking every 120 s (your PC)
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# ───────────────────────── CONFIG (edit these) ─────────────────────────
MOVIE_SLUG = "avengers-doomsday"            # from starcineplex.com/movies/<slug>
BRANCH_SLUGS = ["sks-tower", "centrepoint-uttara"]   # from /branches/<slug>
DEFAULT_INTERVAL = 120                      # seconds between checks in --loop
MIN_INTERVAL = 90                           # never hammer the site faster than this
ALERT_SEATS_BACK = True                     # alert when a sold-out show reopens
SEAT_ALERT_COOLDOWN_MIN = 10                # per show, don't repeat within N min
FAILS_BEFORE_WARNING = 3
HEARTBEAT_EVERY_MIN = 10                    # PC copy marks "I'm alive" this often
PC_ALIVE_WINDOW_MIN = 25                    # cloud copy stays quiet if mark is newer
# ───────────────────────────────────────────────────────────────────────

API = "https://api.kichole.com"
SITE = "https://starcineplex.com"
TZ = ZoneInfo("Asia/Dhaka")
HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
LOG_FILE = HERE / "watcher.log"

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json",
    "Origin": SITE,
    "Referer": SITE + "/",
}


# ───────────────────────── setup ─────────────────────────
def load_dotenv(path: Path = HERE / ".env") -> None:
    """Tiny .env reader so you don't need an extra package."""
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
    log = logging.getLogger("watcher")
    log.setLevel(logging.INFO)
    fmt = DhakaFormatter("%(asctime)s [%(levelname)s] %(message)s")
    handlers = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
    if sys.stdout:  # no console when running hidden with pythonw
        handlers.append(logging.StreamHandler(sys.stdout))
    for h in handlers:
        h.setFormatter(fmt)
        log.addHandler(h)
    return log


log = setup_logging()


# ───────────────────────── HTTP ─────────────────────────
session = requests.Session()
session.headers.update(HEADERS)


def get_json(path: str, params: dict | None = None, retries: int = 3):
    """GET with timeout + retries + exponential backoff."""
    url = API + path
    last = None
    for attempt in range(1, retries + 1):
        try:
            r = session.get(url, params=params, timeout=20)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as e:
            last = e
            log.warning("GET %s failed (attempt %d/%d): %s", path, attempt, retries, e)
            time.sleep(2 ** attempt)
    raise RuntimeError(f"GET {path} failed after {retries} tries: {last}")


def as_list(data):
    """API may return a bare list or {items:[...]} / {data:[...]}."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", "data", "results"):
            if isinstance(data.get(k), list):
                return data[k]
    raise ValueError(f"Unexpected API shape: {str(data)[:200]}")


def name_of(obj) -> str:
    n = obj.get("name", "")
    if isinstance(n, dict):
        return n.get("en") or next(iter(n.values()), "")
    return str(n)


def ensure_chat_id() -> None:
    """If TELEGRAM_CHAT_ID isn't set, find it from the last message sent to the bot
    and save it into .env, so you only ever have to paste the token."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or "PASTE" in token.upper():
        log.error("Open .env in Notepad and paste your bot token after TELEGRAM_BOT_TOKEN=")
        sys.exit(1)
    if chat and chat.lstrip("-").isdigit():
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=20).json()
    except requests.RequestException as e:
        log.error("Couldn't reach Telegram: %s", e)
        sys.exit(1)
    if not r.get("ok"):
        log.error("Telegram rejected the token (%s). Check TELEGRAM_BOT_TOKEN in .env.",
                  r.get("description"))
        sys.exit(1)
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
# Two copies can run: one on the PC and one on GitHub Actions ("cloud").
# The PC copy writes a timestamp into the bot's short description every few
# minutes. The cloud copy reads it, and if the PC copy was alive recently it
# still tracks shows (so it stays up to date) but sends nothing.
MODE = os.environ.get("WATCHER_MODE", "pc").lower()


def _tg(method: str, **data):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", data=data, timeout=20)
    return r.json()


def pc_heartbeat(state: dict) -> None:
    if time.time() - state.get("last_heartbeat", 0) < HEARTBEAT_EVERY_MIN * 60:
        return
    now = int(time.time())
    stamp = datetime.now(TZ).strftime("%d %b %H:%M")
    try:
        res = _tg("setMyShortDescription",
                  short_description=f"Ticket watcher running on PC · last check {stamp} [hb:{now}]")
        if res.get("ok"):
            state["last_heartbeat"] = now
        else:
            log.warning("Heartbeat not saved: %s", res.get("description"))
    except requests.RequestException as e:
        log.warning("Heartbeat failed: %s", e)


def pc_is_alive() -> bool:
    try:
        desc = _tg("getMyShortDescription").get("result", {}).get("short_description", "")
    except requests.RequestException:
        return False
    if "[hb:" not in desc:
        return False
    try:
        hb = int(desc.split("[hb:")[1].split("]")[0])
    except ValueError:
        return False
    return time.time() - hb < PC_ALIVE_WINDOW_MIN * 60


# ───────────────────────── notifications ─────────────────────────
QUIET = False  # set True in the cloud copy while the PC copy is alive


def send(text_html: str) -> None:
    """Send to Telegram (required) and Discord (optional)."""
    if QUIET:
        log.info("PC watcher is on, so the cloud copy stays quiet (not sent).")
        return
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    sent = False
    if token and chat:
        try:
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={"chat_id": chat, "text": text_html, "parse_mode": "HTML",
                      "disable_web_page_preview": "true"},
                timeout=20,
            )
            if r.ok:
                sent = True
            else:
                log.error("Telegram error %s: %s", r.status_code, r.text[:300])
        except requests.RequestException as e:
            log.error("Telegram request failed: %s", e)
    else:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set.")

    hook = os.environ.get("DISCORD_WEBHOOK_URL")
    if hook:
        plain = (text_html.replace("<b>", "**").replace("</b>", "**")
                 .replace("<i>", "_").replace("</i>", "_"))
        plain = html.unescape(plain)
        try:
            requests.post(hook, json={"content": plain[:1900]}, timeout=20)
            sent = True
        except requests.RequestException as e:
            log.error("Discord webhook failed: %s", e)

    if not sent:
        log.error("Notification NOT delivered:\n%s", text_html)


# ───────────────────────── formatting ─────────────────────────
def fmt_time(hhmm: str) -> str:
    return datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0")


def fmt_date(iso: str) -> str:
    return datetime.strptime(iso, "%Y-%m-%d").strftime("%a %d %b")


def fmt_show(s: dict, hall: str) -> str:
    price = s.get("priceRange", {}).get("minPaisa")
    price_txt = f" · from ৳{price // 100:,}" if price else ""
    seats = s.get("availableSeats", 0)
    seats_txt = "SOLD OUT" if seats <= 0 else f"{seats} seat{'s' if seats != 1 else ''} left"
    return (f"{fmt_date(s['date'])} · {fmt_time(s['time'])} · {s.get('format', '')} · "
            f"{html.escape(hall)}{price_txt} · <b>{seats_txt}</b>")


# ───────────────────────── state ─────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state.json was corrupt; starting fresh.")
    return {"shows": {}, "fail_count": 0, "warned_broken": False, "bootstrapped": False}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ───────────────────────── core check ─────────────────────────
def fetch_current() -> tuple[str, dict, dict, list]:
    movie = get_json(f"/catalog/api/movies/{MOVIE_SLUG}")
    movie_id, title = movie["id"], movie.get("title") or MOVIE_SLUG
    if isinstance(title, dict):
        title = title.get("en") or next(iter(title.values()))

    venues = as_list(get_json("/catalog/api/venues"))
    by_slug = {v.get("slug"): v for v in venues}
    missing = [s for s in BRANCH_SLUGS if s not in by_slug]
    if missing:
        raise RuntimeError(f"Branch slug(s) not found: {missing}. Available: {list(by_slug)}")
    targets = {by_slug[s]["id"]: name_of(by_slug[s]) for s in BRANCH_SLUGS}

    halls = {h["id"]: name_of(h) for h in as_list(get_json("/catalog/api/halls"))}

    today = datetime.now(TZ).strftime("%Y-%m-%d")
    shows = [
        s for s in as_list(get_json("/inventory/api/shows", {"movieId": movie_id}))
        if s.get("venueId") in targets
        and s.get("status") == "Selling"
        and s.get("date", "") >= today
    ]
    shows.sort(key=lambda s: (s["date"], s["time"]))
    return title, targets, halls, shows


def check_once(state: dict) -> None:
    try:
        title, targets, halls, shows = fetch_current()
    except Exception as e:  # noqa: BLE001 - we want to catch anything here
        state["fail_count"] = state.get("fail_count", 0) + 1
        log.error("Check failed (%d in a row): %s", state["fail_count"], e)
        if (state["fail_count"] >= FAILS_BEFORE_WARNING and not state.get("warned_broken")
                and not QUIET):
            send("⚠️ <b>Ticket watcher may be broken</b>\n"
                 f"{FAILS_BEFORE_WARNING} checks in a row failed.\n"
                 f"<code>{html.escape(str(e))[:300]}</code>")
            state["warned_broken"] = True
        return

    if state.get("warned_broken"):
        send("✅ Ticket watcher is working again.")
    state["fail_count"], state["warned_broken"] = 0, False

    now = time.time()
    known = state.setdefault("shows", {})
    link = f"{SITE}/movies/{MOVIE_SLUG}"

    # First run: one summary, no flood of "new show" alerts.
    if not state.get("bootstrapped"):
        lines = [f"🎬 <b>{html.escape(title)}</b> — watcher started"]
        for vid, vname in targets.items():
            vs = [s for s in shows if s["venueId"] == vid]
            lines.append(f"\n📍 <b>{html.escape(vname)}</b>")
            lines += [fmt_show(s, halls.get(s["hallId"], "Hall")) for s in vs] or ["No shows listed yet."]
        lines.append(f"\n🔗 {link}")
        send("\n".join(lines))
        for s in shows:
            known[s["id"]] = {"seats": s.get("availableSeats", 0), "last_seat_alert": 0}
        state["bootstrapped"] = True
        log.info("Bootstrapped with %d shows.", len(shows))
        return

    events: dict[str, list[str]] = {}  # venueId -> lines
    for s in shows:
        hall = halls.get(s["hallId"], "Hall")
        seats = s.get("availableSeats", 0)
        prev = known.get(s["id"])
        if prev is None:
            events.setdefault(s["venueId"], []).append("🆕 " + fmt_show(s, hall))
            known[s["id"]] = {"seats": seats, "last_seat_alert": now if seats > 0 else 0}
            continue
        if (ALERT_SEATS_BACK and prev["seats"] <= 0 < seats
                and now - prev.get("last_seat_alert", 0) > SEAT_ALERT_COOLDOWN_MIN * 60):
            events.setdefault(s["venueId"], []).append("🎟 Seats back: " + fmt_show(s, hall))
            prev["last_seat_alert"] = now
        prev["seats"] = seats

    # Forget shows that are gone (past or cancelled) so state stays small.
    live_ids = {s["id"] for s in shows}
    for sid in list(known):
        if sid not in live_ids:
            del known[sid]

    for vid, lines in events.items():
        msg = (f"🎬 <b>{html.escape(title)}</b> — tickets update\n"
               f"📍 <b>{html.escape(targets[vid])}</b>\n\n" + "\n".join(lines) +
               f"\n\n🔗 Book now: {link}")
        send(msg)
        log.info("Alert sent for %s (%d lines).", targets[vid], len(lines))

    if not events:
        open_now = sum(1 for s in shows if s.get("availableSeats", 0) > 0)
        log.info("No changes. %d shows tracked, %d with seats.", len(shows), open_now)


# ───────────────────────── main ─────────────────────────
def main() -> None:
    load_dotenv()
    ap = argparse.ArgumentParser(description="STAR Cineplex ticket watcher")
    ap.add_argument("--test", action="store_true", help="send a test notification and exit")
    ap.add_argument("--loop", action="store_true", help="keep running")
    ap.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="seconds between checks")
    ap.add_argument("--reset", action="store_true", help="forget saved state (resend summary)")
    args = ap.parse_args()
    ensure_chat_id()

    if args.test:
        send("✅ Test from your STAR Cineplex ticket watcher. Notifications work!")
        log.info("Test message sent (check Telegram).")
        return

    if args.reset and STATE_FILE.exists():
        STATE_FILE.unlink()

    interval = max(args.interval, MIN_INTERVAL)
    global QUIET
    while True:
        state = load_state()
        if MODE == "cloud":
            QUIET = pc_is_alive()
            log.info("Cloud run. PC watcher alive: %s", QUIET)
        else:
            pc_heartbeat(state)
        check_once(state)
        save_state(state)
        if not args.loop:
            break
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log.info("Stopped.")
