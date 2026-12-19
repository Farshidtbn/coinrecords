#!/usr/bin/env python3
"""
tg_mentions.py  v1  (stdlib only)

Free "narrative" proxy: per-day activity of PUBLIC Telegram channels (t.me/s/<channel>), going back in time.
Put channel names (one per line, without @) in  data/context/tg_channels.txt  (lines starting with # are ignored).
Output data/context/tg_mentions.txt :  day|channel|posts|distinct_0x_addresses|distinct_$tickers|distinct_$tickers_list
Only COMPLETED UTC days are stored; first run goes back --days (default 60); later runs continue from the last stored day.
  python3 tg_mentions.py            python3 tg_mentions.py --selftest
"""
import html
import os
import re
import sys
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone

DIR = "data/context"
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
TICK = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,14})")


def fetch(url):
    for i in range(4):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            time.sleep(3 * (i + 1))
    return None


def parse_page(h, ch):
    out = []
    for p in re.split(r'(?=data-post="%s/\d+")' % re.escape(ch), h):
        m = re.match(r'data-post="%s/(\d+)"' % re.escape(ch), p)
        if not m:
            continue
        t = re.search(r'<time[^>]*datetime="([^"]+)"', p)
        b = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', p, re.S)
        txt = html.unescape(re.sub(r"<[^>]+>", " ", b.group(1))) if b else ""
        try:
            day = datetime.fromisoformat(t.group(1)).astimezone(timezone.utc).strftime("%Y-%m-%d") if t else ""
        except ValueError:
            day = ""
        out.append((int(m.group(1)), day, txt))
    return out


LINK = re.compile(r'(?:href="https?://t\.me/|@)([A-Za-z][A-Za-z0-9_]{4,31})(?=["\s<.,)/?]|$)')
SKIP = {"s", "joinchat", "addstickers", "proxy", "share", "socks", "bot", "telegram", "username"}
FOUND = set()


def find_channels(h, own):
    """Snowball: channel names linked or @-mentioned on a page (bots and own name ignored)."""
    for m in LINK.findall(h):
        n = m.lower()
        if n not in SKIP and n != own.lower() and not n.endswith("bot"):
            FOUND.add(n)


def stats(posts):
    d = defaultdict(lambda: [0, set(), set()])
    for _id, day, txt in posts:
        if not day:
            continue
        d[day][0] += 1
        d[day][1].update(a.lower() for a in ADDR.findall(txt))
        d[day][2].update(t.upper() for t in TICK.findall(txt))
    return d


def last_stored(path, ch):
    last = ""
    if os.path.exists(path):
        for ln in open(path, encoding="utf-8"):
            c = ln.rstrip("\n").split("|")
            if len(c) >= 3 and c[1] == ch:
                last = max(last, c[0])
    return last


def scrape(ch, days, path):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stop_day = last_stored(path, ch)
    oldest_allowed = datetime.fromtimestamp(time.time() - days * 86400, timezone.utc).strftime("%Y-%m-%d")
    allp, before, pages = [], None, 0
    while pages < 400:
        h = fetch("https://t.me/s/%s%s" % (ch, "?before=%d" % before if before else ""))
        if not h:
            break
        ps = parse_page(h, ch)
        if not ps:
            break
        find_channels(h, ch)
        allp += ps
        pages += 1
        lowest = min(x[0] for x in ps)
        old_day = min((x[1] for x in ps if x[1]), default=today)
        if lowest <= 1 or old_day <= (stop_day or oldest_allowed):
            break
        before = lowest
        time.sleep(1.2)
    d = stats(allp)
    lines = []
    for day in sorted(d):
        if day >= today or day <= (stop_day or ""):
            continue
        posts, addrs, ticks = d[day]
        lines.append("%s|%s|%d|%d|%d|%s" % (day, ch, posts, len(addrs), len(ticks), ",".join(sorted(ticks))[:300]))
    if lines:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    return len(lines), pages


MAX_CHANNELS, TEST_PER_RUN, BUDGET_S = 1000, 60, 2400


def snowball(seeds, path):
    """Test new candidate names (public web preview exists?) and remember them. Returns list of ok names."""
    known = {}
    if os.path.exists(path):
        for ln in open(path, encoding="utf-8"):
            c = ln.strip().split("|")
            if len(c) >= 2:
                known[c[0]] = "|".join(c[1:])
    todo = [n for n in sorted(FOUND) if n not in known and n not in {x.lower() for x in seeds}][:TEST_PER_RUN]
    for n in todo:
        h = fetch("https://t.me/s/" + n)
        if h and "tgme_widget_message" in h:
            subs = re.search(r'counter_value">([^<]+)</span>\s*<span class="counter_type">subscribers', h)
            title = re.search(r'tgme_channel_info_header_title"[^>]*>(?:<span[^>]*>)?([^<]+)', h)
            known[n] = "ok|%s|%s" % (subs.group(1) if subs else "?", (title.group(1).strip() if title else "?").replace("|", "/")[:50])
        else:
            known[n] = "no"
        time.sleep(1.2)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join("%s|%s\n" % kv for kv in sorted(known.items())))
    return [n for n, v in known.items() if v.startswith("ok")]


def selftest():
    h = ('<div data-post="abc/5"><div class="tgme_widget_message_text">New $PEPE 0x%s buy $pepe</div>'
         '<time datetime="2026-12-01T10:00:00+00:00"></time></div>'
         '<div data-post="abc/6"><div class="tgme_widget_message_text">hello</div>'
         '<time datetime="2026-12-01T11:00:00+00:00"></time></div>') % ("a" * 40)
    ps = parse_page(h, "abc")
    st = stats(ps)["2026-12-01"]
    assert st[0] == 2 and len(st[1]) == 1 and st[2] == {"PEPE"}
    find_channels('<a href="https://t.me/Some_Chan1">x</a> @other_chan, t.me/s/foo @my_bot', "abc")
    assert FOUND == {"some_chan1", "other_chan"}, FOUND
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    days = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 60
    os.makedirs(DIR, exist_ok=True)
    lp = os.path.join(DIR, "tg_channels.txt")
    if not os.path.exists(lp):
        print("Create data/context/tg_channels.txt with one public channel name per line (no @). Nothing to do.")
        return
    chans = [x.strip().lstrip("@") for x in open(lp, encoding="utf-8") if x.strip() and not x.startswith("#")]
    out = os.path.join(DIR, "tg_mentions.txt")
    dpath = os.path.join(DIR, "tg_discovered.txt")
    if os.path.exists(dpath):          # channels found earlier by snowball (status ok)
        chans += [x.split("|")[0] for x in open(dpath, encoding="utf-8") if x.split("|")[1:2] == ["ok"]][:MAX_CHANNELS]
    res = {}
    allc = list(dict.fromkeys(chans))
    r = (int(time.time()) // 86400 * 37) % max(1, len(allc))      # rotate start so every channel gets its turn
    start = time.time()
    for ch in allc[r:] + allc[:r]:
        if time.time() - start > BUDGET_S:
            break
        try:
            res[ch] = scrape(ch, days, out)
        except Exception as e:
            res[ch] = "error_%s" % type(e).__name__
    ok = snowball(chans, dpath)
    print("TG MENTIONS (days_written, pages):", res)
    print("snowball: candidates found=%d, working public channels known=%d" % (len(FOUND), len(ok)))


if __name__ == "__main__":
    main()
