#!/usr/bin/env python3
"""
cr_scrape.py  v4  (stdlib only - works in Termux with just: pkg install python)

Collects every post of the public channel t.me/s/CoinRecords into ONE text file.

  python cr_scrape.py --test   # read one page only, show parse result, write nothing
  python cr_scrape.py          # full run; safe to stop (Ctrl+C) and run again, it resumes

Output: coinrecords_posts.txt is saved in the phone's normal Downloads folder
  (/storage/emulated/0/Download), NOT inside Termux. One-time setup in Termux:
      termux-setup-storage      (allow the permission popup)
  You can also run the script itself from Downloads, so nothing of yours lives in Termux:
      python /storage/emulated/0/Download/cr_scrape.py --test
  Optional: --out /some/other/path.txt   (folders are created automatically)
  --stats : only print statistics of an existing output file
  On GitHub Actions: python3 cr_scrape.py --out data/coinrecords_posts.txt
  Columns separated by |
  id|time_utc|kind|chain|pair|name|price|other_price|dir|chg|unit|other_age_s|fdv|tx_new|tx_other|raw
  tx_new = Etherscan tx hash of the new ATH/ATL swap, tx_other = tx hash of the previous opposite extreme
  kind = ATH / ATL / RAW (RAW = any other post, text kept in the last column)
  price/other_price = USD, subscript notation (0.0~4~2671) already expanded
  other_age_s = age (seconds) of the opposite extreme as printed by the bot
"""
import html
import os
import re
import sys
import time
import urllib.error
import urllib.request

CHANNEL = "CoinRecords"
BASE = "https://t.me/s/" + CHANNEL
FILENAME = "coinrecords_posts.txt"
UA = ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36")
SLEEP = 1.5
BYTES = [0]

SUB = str.maketrans("\u2080\u2081\u2082\u2083\u2084\u2085\u2086\u2087\u2088\u2089",
                    "0123456789")
UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400,
         "week": 604800, "month": 2592000, "year": 31536000}

MAIN_RE = re.compile(
    r"hit a new (ATH|ATL) of \$([\d.,\u2080-\u2089]+?)\s*,?\s*(up|down) ([\d.,]+)(X|%) "
    r"from it's (?:ATH|ATL) of \$([\d.,\u2080-\u2089]+?) \((.+?)\)\s*"
    r"FDV: \$([\d.,]+)")


def fetch(url, tries=6):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                BYTES[0] += len(raw)
                return raw.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            wait = 5 * (i + 1)
            if e.code == 429:
                try:
                    wait = max(wait, int(e.headers.get("Retry-After", wait)))
                except (TypeError, ValueError):
                    pass
            time.sleep(wait)
        except Exception:
            time.sleep(3 * (i + 1))
    return None


def parse_price(s):
    s = s.replace(",", "")
    m = re.match(r"0\.0([\u2080-\u2089]+)(\d+)$", s)
    if m:
        n = int(m.group(1).translate(SUB))
        return "0." + "0" * n + m.group(2)
    return s


def parse_ago(s):
    total = 0
    for m in re.finditer(r"(\d+|an?)\s+(second|minute|hour|day|week|month|year)s?", s):
        n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        total += n * UNITS[m.group(2)]
    return total


def clean(s):
    return s.replace("|", "/").replace("\n", " ").strip()


def parse_page(h):
    rows = []
    parts = re.split(r'(?=data-post="%s/\d+")' % CHANNEL, h)
    for p in parts:
        m = re.match(r'data-post="%s/(\d+)"' % CHANNEL, p)
        if not m:
            continue
        mid = int(m.group(1))
        t = re.search(r'<time[^>]*datetime="([^"]+)"', p)
        dt = t.group(1) if t else ""
        b = re.search(r'tgme_widget_message_text[^>]*>(.*?)</div>', p, re.S)
        body = b.group(1) if b else ""
        a = re.search(r'href="https://dexscreener\.com/([A-Za-z0-9_-]+)/(0x[0-9a-fA-F]{40})"[^>]*>(.*?)</a>',
                      body, re.S)
        txs = re.findall(r'etherscan\.io/tx/(0x[0-9a-fA-F]{64})', body)
        tx_new = txs[0].lower() if len(txs) > 0 else ""
        tx_other = txs[1].lower() if len(txs) > 1 else ""
        txt = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", " ", body)))
        txt = " ".join(txt.split())
        mm = MAIN_RE.search(txt)
        if mm and a:
            kind, price, d, chg, unit, oprice, ago, fdv = mm.groups()
            name = clean(html.unescape(re.sub(r"<[^>]+>", "", a.group(3))))
            line = "|".join([
                str(mid), dt, kind, a.group(1), a.group(2).lower(), name,
                parse_price(price), parse_price(oprice), d, chg.replace(",", ""),
                unit, str(parse_ago(ago)), fdv.replace(",", ""),
                tx_new, tx_other, ""])
            rows.append((mid, line, True))
        else:
            line = "|".join([str(mid), dt, "RAW", "", "", "", "", "", "", "", "",
                             "", "", "", "", clean(txt)[:300]])
            rows.append((mid, line, False))
    return rows


def pick_out():
    """Return the output path in shared phone storage, or None if not reachable."""
    if "--out" in sys.argv:
        i = sys.argv.index("--out")
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    for d in ("/storage/emulated/0/Download",
              os.path.expanduser("~/storage/downloads"),
              os.path.expanduser("~/storage/shared/Download")):
        if os.path.isdir(d) and os.access(d, os.W_OK):
            return os.path.join(d, FILENAME)
    return None


def stats(out):
    n = ath = atl = other = 0
    pairs, chains = set(), {}
    tmin = tmax = None
    with open(out, encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("#"):
                continue
            c = ln.rstrip("\n").split("|")
            if len(c) < 16:
                continue
            n += 1
            if c[2] == "ATH":
                ath += 1
            elif c[2] == "ATL":
                atl += 1
            else:
                other += 1
            if c[4]:
                pairs.add(c[4])
                chains[c[3]] = chains.get(c[3], 0) + 1
            if c[1]:
                tmin = c[1] if tmin is None or c[1] < tmin else tmin
                tmax = c[1] if tmax is None or c[1] > tmax else tmax
    lines = [
        "STATS %s" % out,
        "posts=%d  ATH=%d  ATL=%d  other(RAW)=%d" % (n, ath, atl, other),
        "unique_pairs=%d  chains=%s" % (len(pairs), chains),
        "first_post=%s  last_post=%s" % (tmin, tmax),
        "file_size_MB=%.2f  downloaded_this_run_MB=%.1f" % (os.path.getsize(out) / 1e6, BYTES[0] / 1e6),
    ]
    text = "\n".join(lines)
    print(text)
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as g:
            g.write("```\n" + text + "\n```\n")


def main():
    test = "--test" in sys.argv
    out = pick_out()
    if "--stats" in sys.argv:
        if out and os.path.exists(out):
            stats(out)
        else:
            print("output file not found")
        return
    if out is None and not test:
        print("Phone storage is not reachable from Termux.")
        print("Run once:  termux-setup-storage   (allow the permission), then run this again.")
        return
    seen, min_id = set(), None
    if os.path.exists(out) and not test:
        with open(out, encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("#"):
                    continue
                try:
                    i = int(ln.split("|", 1)[0])
                except ValueError:
                    continue
                seen.add(i)
                min_id = i if min_id is None else min(min_id, i)
    if not test and out and os.path.dirname(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
    if not test and not os.path.exists(out):
        with open(out, "w", encoding="utf-8") as f:
            f.write("# id|time_utc|kind|chain|pair|name|price|other_price|dir|chg|unit|other_age_s|fdv|tx_new|tx_other|raw\n")

    before = min_id
    pages = total = parsed = 0
    try:
        while True:
            url = BASE + ("?before=%d" % before if before else "")
            h = fetch(url)
            if h is None:
                print("Network error - run again later, it will resume.")
                break
            rows = parse_page(h)
            if not rows:
                print("No posts found (end of channel, or page layout differs).")
                if test:
                    print(h[:1500])
                break
            new = [r for r in rows if r[0] not in seen]
            if test:
                print("posts on page:", len(rows), "| parsed ATH/ATL:", sum(1 for r in rows if r[2]))
                for r in rows[:6]:
                    print(r[1])
                break
            with open(out, "a", encoding="utf-8") as f:
                for mid, line, ok in sorted(new, key=lambda r: -r[0]):
                    f.write(line + "\n")
                    seen.add(mid)
                    parsed += 1 if ok else 0
            total += len(new)
            pages += 1
            lowest = min(r[0] for r in rows)
            if pages % 10 == 0:
                print("pages=%d posts=%d parsed=%d lowest_id=%d" % (pages, total, parsed, lowest))
            if lowest <= 1 or (before is not None and lowest >= before):
                break
            before = lowest
            time.sleep(SLEEP)
    except KeyboardInterrupt:
        print("Stopped. Run again to resume.")
    print("done: pages=%d new_posts=%d parsed_ath_atl=%d -> %s" % (pages, total, parsed, out))
    if not test and out and os.path.exists(out):
        stats(out)


if __name__ == "__main__":
    main()
