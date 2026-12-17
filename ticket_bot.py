#!/usr/bin/env python3
"""
Ticket Watch Bot
----------------
Checks web pages for ticket news and pings you on Telegram.
Runs on GitHub Actions every ~10 minutes (see .github/workflows/ticket-bot.yml).

What it watches lives in watches.json. You can edit that file, or just message
your bot on Telegram (send /help to see the commands).

Watch types:
  items     A listing page (e.g. HYROX "Find my Race"). Alerts when a new item
            matching your keywords appears, or an item's text changes
            (e.g. "Find out more" -> "Buy Tickets").
  keywords  One page. Alerts when any phrase in alert_when_found appears, or a
            phrase in alert_when_gone disappears (e.g. "Coming soon" vanishes).
  changes   One page. Alerts whenever the page text changes, with the new lines.
  news      A Google News search. Alerts on new headlines for your query.
"""
import datetime as dt
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

ROOT = os.path.dirname(os.path.abspath(__file__))
WATCHES_FILE = os.path.join(ROOT, "watches.json")
STATE_FILE = os.path.join(ROOT, "state.json")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
FAIL_ALERT_AFTER = 6          # consecutive failed checks before warning you (~1 hour)
MAX_ALERTS_PER_WATCH = 8      # keep a big page change from flooding your phone
DEFAULT_HOT_WORDS = ["Buy Tickets", "Tickets on sale", "On sale", "Register now", "Book now"]


# ----------------------------------------------------------------- helpers
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def norm(s):
    return re.sub(r"\s+", " ", s or "").strip()


def contains(text, phrase):
    return phrase.lower() in text.lower()


def short(s, n=160):
    s = norm(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def h8(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:10]


def fetch(url):
    r = requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        timeout=30,
    )
    r.raise_for_status()
    return r.text


def soup_of(html):
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "template"]):
        tag.decompose()
    return soup


def text_lines(soup):
    return [l for l in (norm(x) for x in soup.get_text("\n").split("\n")) if l]


# ---------------------------------------------------------------- telegram
def tg(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params, timeout=30)
    r.raise_for_status()
    return r.json()


def send(text):
    """Send a Telegram message. Returns True if delivered (or printed when no token)."""
    if not TOKEN or not CHAT_ID:
        print("[no Telegram configured] " + text.replace("\n", " | "))
        return True
    try:
        for i in range(0, len(text), 4000):
            tg("sendMessage", chat_id=CHAT_ID, text=text[i : i + 4000],
               disable_web_page_preview=True)
        return True
    except Exception as e:  # noqa: BLE001
        print(f"Telegram send failed: {e}")
        return False


# ------------------------------------------------------------------ checks
def check_items(w, st, first):
    """Listing page: each link matching link_pattern is one item ("card")."""
    url = w["url"]
    soup = soup_of(fetch(url))
    pattern = re.compile(w.get("link_pattern", "."))

    def key_of(a):
        return urljoin(url, a["href"]).split("#")[0].rstrip("/")

    def matching_keys(node):
        return {key_of(a) for a in node.find_all("a", href=True) if pattern.search(key_of(a))}

    items = {}
    for a in soup.find_all("a", href=True):
        k = key_of(a)
        if not pattern.search(k) or k in items:
            continue
        # Climb up to the biggest block that still belongs only to this item = its card.
        node = a
        while node.parent is not None and node.parent.name not in ("body", "html", "[document]"):
            if matching_keys(node.parent) != {k}:
                break
            node = node.parent
        items[k] = short(node.get_text(" "), 300)

    if not items:
        raise RuntimeError("found no items on the page (layout may have changed)")

    kws = w.get("keywords", [])
    hot = w.get("hot_words", DEFAULT_HOT_WORDS)

    def wanted(text):
        return not kws or any(contains(text, k) for k in kws)

    old_items = st.get("items", {})
    old_kws = st.get("keywords", kws)
    alerts = []
    if not first:
        for k, text in items.items():
            if not wanted(text):
                continue
            old = old_items.get(k)
            if old is None:
                alerts.append(f"🆕 New on {w['name']}:\n{text}\n{k}")
            elif old != text:
                fire = any(contains(text, x) and not contains(old, x) for x in hot)
                head = "🚨 TICKETS MAY BE OPEN" if fire else "🔄 Update"
                alerts.append(f"{head} — {w['name']}:\nBefore: {old}\nNow: {text}\n{k}")
            elif not (not old_kws or any(contains(text, x) for x in old_kws)):
                alerts.append(f"👀 Now tracking on {w['name']}:\n{text}\n{k}")

    st["items"] = items
    st["keywords"] = kws
    matched = [t for t in items.values() if wanted(t)]
    summary = (f"{len(matched)} matching item(s)" + (":\n• " + "\n• ".join(short(t, 120) for t in matched[:15]) if matched else
               " (none yet — will alert when one appears)"))
    return alerts, summary


def check_keywords(w, st, first):
    text = "\n".join(text_lines(soup_of(fetch(w["url"]))))
    found = sorted(k for k in w.get("alert_when_found", []) if contains(text, k))
    gone = sorted(k for k in w.get("alert_when_gone", []) if not contains(text, k))
    alerts = []
    if not first:
        nf = [k for k in found if k not in st.get("found", [])]
        ng = [k for k in gone if k not in st.get("gone", [])]
        if nf:
            alerts.append(f"🚨 {w['name']}: page now shows " + ", ".join(f'"{k}"' for k in nf) + f"\n{w['url']}")
        if ng:
            alerts.append(f"🚨 {w['name']}: page no longer shows " + ", ".join(f'"{k}"' for k in ng) + f"\n{w['url']}")
    st["found"], st["gone"] = found, gone
    parts = []
    if w.get("alert_when_found"):
        parts.append("shows: " + (", ".join(found) or "none of your keywords yet"))
    if w.get("alert_when_gone"):
        parts.append("gone: " + (", ".join(gone) or "nothing yet"))
    return alerts, "; ".join(parts)


def check_changes(w, st, first):
    soup = soup_of(fetch(w["url"]))
    if w.get("selector"):
        nodes = soup.select(w["selector"])
        if not nodes:
            raise RuntimeError(f"selector {w['selector']!r} matched nothing")
        lines = [l for n in nodes for l in text_lines(n)]
    else:
        lines = text_lines(soup)
    ignore = [re.compile(p, re.I) for p in w.get("ignore", [])]
    lines = [l for l in lines if not any(p.search(l) for p in ignore)]
    hashes = sorted({h8(l) for l in lines})
    alerts = []
    if not first and hashes != st.get("lines", []):
        old = set(st.get("lines", []))
        added = [l for l in dict.fromkeys(lines) if h8(l) not in old]
        body = "\n".join("+ " + short(l, 140) for l in added[:10]) or "(some text was removed)"
        alerts.append(f"🔄 {w['name']} changed:\n{body}\n{w['url']}")
    st["lines"] = hashes
    return alerts, f"watching {len(lines)} lines of text"


def check_news(w, st, first):
    q = w["query"]
    url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-MY&gl=MY&ceid=MY:en"
    root = ET.fromstring(fetch(url))
    entries = []
    for it in root.iter("item"):
        title = norm(it.findtext("title"))
        link = norm(it.findtext("link"))
        guid = norm(it.findtext("guid")) or link
        entries.append((h8(guid), title, link))
    seen = set(st.get("seen", []))
    alerts = []
    if not first:
        for gid, title, link in entries:
            if gid not in seen:
                alerts.append(f"📰 {w['name']}:\n{title}\n{link}")
    st["seen"] = list(dict.fromkeys([e[0] for e in entries] + st.get("seen", [])))[:400]
    latest = entries[0][1] if entries else "no results yet"
    return alerts, f"latest: {short(latest, 120)}"


CHECKS = {"items": check_items, "keywords": check_keywords, "changes": check_changes, "news": check_news}


# ---------------------------------------------------------------- commands
HELP = """Ticket bot commands:

/list — what I'm watching
/status — latest status of each watch
/hyrox <city> — watch HYROX Find my Race for a city (e.g. /hyrox Singapore)
/watch <url> | word1, word2 — alert when the page shows any of these words
/gone <url> | word — alert when the word disappears (e.g. "Coming soon")
/page <url> — alert on any change to the page
/news <search words> — alert on new news headlines
/remove <id> — stop a watch (ids are in /list)
/help — this message

I check about every 10 minutes, so replies can take a few minutes."""


def next_id(watches):
    nums = [int(w["id"]) for w in watches["watches"] if str(w["id"]).isdigit()]
    return str(max(nums, default=0) + 1)


def split_url_words(arg):
    if "|" in arg:
        url, words = arg.split("|", 1)
    else:
        url, _, words = arg.partition(" ")
    url = url.strip()
    words = [w.strip().strip('"') for w in words.split(",") if w.strip()]
    return url, words


def valid_url(u):
    p = urlparse(u)
    return p.scheme in ("http", "https") and bool(p.netloc)


def handle_command(text, watches, state):
    """Returns (reply, watches_changed)."""
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    arg = arg.strip()
    W = watches["watches"]

    if cmd in ("/start", "/help"):
        return HELP, False

    if cmd == "/list":
        if not W:
            return "Not watching anything yet. Send /help.", False
        lines = []
        for w in W:
            what = w.get("url") or w.get("query", "")
            extra = ""
            if w["type"] == "items" and w.get("keywords"):
                extra = " — keywords: " + ", ".join(w["keywords"])
            if w["type"] == "keywords":
                extra = " — " + ", ".join(w.get("alert_when_found", []) + [f"gone:{x}" for x in w.get("alert_when_gone", [])])
            lines.append(f"[{w['id']}] {w['name']} ({w['type']}){extra}\n    {what}")
        return "Watching:\n" + "\n".join(lines), False

    if cmd == "/status":
        ws = state.get("watches", {})
        out = []
        for w in W:
            st = ws.get(str(w["id"]), {})
            s = st.get("summary", "not checked yet")
            if st.get("fails"):
                s += f"\n    ⚠️ last {st['fails']} check(s) failed: {st.get('error', '')}"
            out.append(f"[{w['id']}] {w['name']}: {s}")
        return "\n\n".join(out) or "Nothing to report.", False

    if cmd == "/hyrox":
        if not arg:
            return "Which city? e.g. /hyrox Singapore", False
        hx = next((w for w in W if w["id"] == "hyrox"), None)
        if hx is None:
            hx = {"id": "hyrox", "type": "items", "name": "HYROX races",
                  "url": "https://hyrox.com/find-my-race/", "link_pattern": "/event/", "keywords": []}
            W.append(hx)
        if any(k.lower() == arg.lower() for k in hx["keywords"]):
            return f"Already watching HYROX for {arg}.", False
        hx["keywords"].append(arg)
        return f"✅ Added {arg} to HYROX watch. Keywords now: {', '.join(hx['keywords'])}", True

    if cmd in ("/watch", "/gone"):
        url, words = split_url_words(arg)
        if not valid_url(url) or not words:
            ex = "/watch https://example.com/tickets | on sale, buy now" if cmd == "/watch" else "/gone https://example.com/event | coming soon"
            return f"Format: {ex}", False
        wid = next_id(watches)
        w = {"id": wid, "type": "keywords", "name": f"{urlparse(url).netloc} ({', '.join(words)})", "url": url}
        w["alert_when_found" if cmd == "/watch" else "alert_when_gone"] = words
        W.append(w)
        return f"✅ Added watch [{wid}]. I'll confirm what the page shows on the next check.", True

    if cmd == "/page":
        if not valid_url(arg):
            return "Format: /page https://example.com/event", False
        wid = next_id(watches)
        W.append({"id": wid, "type": "changes", "name": f"{urlparse(arg).netloc} page", "url": arg})
        return f"✅ Added watch [{wid}] for any change on that page.", True

    if cmd == "/news":
        if not arg:
            return "Format: /news HYROX Kuala Lumpur 2027 tickets", False
        wid = next_id(watches)
        W.append({"id": wid, "type": "news", "name": f"News: {arg}", "query": arg})
        return f"✅ Added news watch [{wid}] for “{arg}”.", True

    if cmd == "/remove":
        w = next((w for w in W if str(w["id"]) == arg), None)
        if not w:
            return f"No watch with id {arg!r}. Send /list to see ids.", False
        W.remove(w)
        state.get("watches", {}).pop(str(w["id"]), None)
        return f"🗑 Removed [{w['id']}] {w['name']}.", True

    return "I didn't get that. Send /help for commands.", False


def process_commands(watches, state):
    if not TOKEN or not CHAT_ID:
        return False
    try:
        res = tg("getUpdates", offset=state.get("tg_offset", 0), timeout=0)
    except Exception as e:  # noqa: BLE001
        print(f"Could not read Telegram messages: {e}")
        return False
    changed = False
    for u in res.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != CHAT_ID:
            continue  # ignore anyone who isn't you
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            continue
        reply, ch = handle_command(text, watches, state)
        changed |= ch
        if reply:
            send(reply)
    return changed


# -------------------------------------------------------------------- main
def main():
    watches = load_json(WATCHES_FILE, {"settings": {}, "watches": []})
    state = load_json(STATE_FILE, {})

    process_commands(watches, state)

    wstate = state.setdefault("watches", {})
    alerts = list(state.pop("pending", []))  # retry anything that failed to send last time
    first_reports = []

    for w in watches["watches"]:
        if not w.get("enabled", True):
            continue
        st = wstate.setdefault(str(w["id"]), {})
        first = not st.get("ready")
        try:
            new_alerts, summary = CHECKS[w["type"]](w, st, first)
            alerts += new_alerts[:MAX_ALERTS_PER_WATCH]
            if len(new_alerts) > MAX_ALERTS_PER_WATCH:
                alerts.append(f"…and {len(new_alerts) - MAX_ALERTS_PER_WATCH} more changes on {w['name']}.")
            st["summary"] = summary
            if first:
                first_reports.append(f"👁 Now watching [{w['id']}] {w['name']}\n{summary}")
            st["ready"] = True
            if st.get("fails", 0) >= FAIL_ALERT_AFTER:
                alerts.append(f"✅ {w['name']} is working again.")
            st.pop("fails", None)
            st.pop("error", None)
        except Exception as e:  # noqa: BLE001
            st["fails"] = st.get("fails", 0) + 1
            st["error"] = short(str(e), 150)
            print(f"[{w['id']}] check failed: {e}")
            if st["fails"] == FAIL_ALERT_AFTER:
                alerts.append(
                    f"⚠️ I haven't been able to check {w['name']} for about an hour.\n"
                    f"Reason: {st['error']}\nThe site may be blocking bots or changed its layout."
                )

    # forget state for watches that were removed
    ids = {str(w["id"]) for w in watches["watches"]}
    for k in list(wstate):
        if k not in ids:
            del wstate[k]

    # weekly "I'm still alive" summary (also keeps the GitHub repo active)
    week = dt.date.today().isocalendar()
    week_key = f"{week[0]}-W{week[1]:02d}"
    if state.get("week") and state["week"] != week_key and watches.get("settings", {}).get("weekly_summary", True):
        lines = [f"[{w['id']}] {w['name']}: {wstate.get(str(w['id']), {}).get('summary', '—')}" for w in watches["watches"]]
        alerts.append("🗓 Weekly check-in — still watching:\n\n" + "\n\n".join(lines))
    state["week"] = week_key

    unsent = [a for a in first_reports + alerts if not send(a)]
    # only re-queue real alerts, not first-time confirmations
    state["pending"] = [a for a in unsent if a in alerts][:30]
    if not state["pending"]:
        state.pop("pending")

    save_json(WATCHES_FILE, watches)
    save_json(STATE_FILE, state)
    print(f"Done. {len(alerts)} alert(s), {len(first_reports)} new watch(es).")


if __name__ == "__main__":
    main()
