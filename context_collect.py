#!/usr/bin/env python3
"""
context_collect.py  v1  (stdlib only; needs gt_collect.py in the same folder for GeckoTerminal calls)

Stores MARKET CONTEXT as plain text so it can be used later in backtests and signals:
  data/context/fng.txt                 ts|value|class            Fear & Greed index (alternative.me) - full history on first run
  data/context/ETHUSDT_1h.txt          ts|o|h|l|c|volume         Binance public market data, hourly (first run: ~1000 days)
  data/context/BTCUSDT_1h.txt          same
  data/context/dex_daily_<chain>.txt   day_ts|volume_usd         DefiLlama DEX volume per chain, daily history (first run: all)
  data/context/dex_now.txt             ts|chain|total24h|change_1d   hourly snapshot
  data/context/trending.txt            ts|net|rank|pool|liq|fdv|vol_h24   GeckoTerminal trending pools (NO history exists: collected from now on)
Every source is best effort: a failing source is skipped and reported, never stops the run.
  python3 context_collect.py            python3 context_collect.py --selftest
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

import gt_collect as gt

OUT = "data/context"
UA = "Mozilla/5.0 (research data collector)"
CHAINS = ["Ethereum", "Base", "Arbitrum", "BSC", "Solana", "Polygon", "Optimism", "Avalanche"]
TREND_NETS = ["eth", "base", "arbitrum", "bsc", "polygon_pos", "optimism", "avax", "solana"]
ERR = []


def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            time.sleep(2 * (i + 1))
            last = type(e).__name__
    ERR.append("%s %s" % (url.split("?")[0][:60], last))
    return None


def last_ts(path):
    if not os.path.exists(path):
        return 0
    last = 0
    with open(path, encoding="utf-8") as f:
        for ln in f:
            try:
                last = max(last, int(ln.split("|", 1)[0]))
            except ValueError:
                pass
    return last


def append(path, lines):
    if lines:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def parse_fng(js):
    out = []
    for d in (js or {}).get("data") or []:
        try:
            out.append((int(d["timestamp"]), d["value"], d.get("value_classification", "")))
        except (KeyError, ValueError):
            pass
    return sorted(out)


def parse_klines(js):
    out = []
    for k in js or []:
        try:
            out.append((int(k[0]) // 1000, k[1], k[2], k[3], k[4], k[5]))
        except (IndexError, ValueError, TypeError):
            pass
    return out


def parse_llama(js):
    chart = (js or {}).get("totalDataChart") or []
    daily = [(int(x[0]), float(x[1])) for x in chart if len(x) >= 2 and x[1] is not None]
    return daily, (js or {}).get("total24h"), (js or {}).get("change_1d")


def do_fng():
    p = os.path.join(OUT, "fng.txt")
    since = last_ts(p)
    rows = [r for r in parse_fng(get("https://api.alternative.me/fng/?limit=0&format=json")) if r[0] > since]
    append(p, ["%d|%s|%s" % r for r in rows])
    return len(rows)


def do_klines(symbol, backfill_days=1000):
    p = os.path.join(OUT, "%s_1h.txt" % symbol)
    since = last_ts(p)
    start = (since + 3600) * 1000 if since else int((time.time() - backfill_days * 86400) * 1000)
    n = 0
    for _ in range(40):
        js = get("https://data-api.binance.vision/api/v3/klines?" + urllib.parse.urlencode(
            {"symbol": symbol, "interval": "1h", "limit": 1000, "startTime": start}))
        rows = parse_klines(js)
        if not rows:
            break
        append(p, ["%d|%s|%s|%s|%s|%s" % r for r in rows])
        n += len(rows)
        start = (rows[-1][0] + 3600) * 1000
        if len(rows) < 1000:
            break
    return n


def do_llama():
    n = 0
    now = int(time.time())
    for chain in CHAINS:
        js = get("https://api.llama.fi/overview/dexs/%s?excludeTotalDataChartBreakdown=true" % urllib.parse.quote(chain))
        daily, t24, ch = parse_llama(js)
        p = os.path.join(OUT, "dex_daily_%s.txt" % chain)
        since = last_ts(p)
        rows = [(ts, v) for ts, v in daily if ts > since]
        append(p, ["%d|%.0f" % r for r in rows])
        append(os.path.join(OUT, "dex_now.txt"), ["%d|%s|%s|%s" % (now, chain, t24, ch)] if t24 is not None else [])
        n += len(rows)
    return n


def do_trending():
    now = int(time.time())
    rows = []
    for net in TREND_NETS:
        js = gt.api("/networks/%s/trending_pools" % net)
        for i, it in enumerate((js or {}).get("data") or [], 1):
            p = gt.parse_pool(it)
            rows.append("%d|%s|%d|%s|%.0f|%.0f|%.0f" % (now, net, i, p["addr"], p["liq"], p["fdv"], p["vol_h24"]))
    append(os.path.join(OUT, "trending.txt"), rows)
    return len(rows)


def selftest():
    assert parse_fng({"data": [{"value": "40", "value_classification": "Fear", "timestamp": "200"},
                               {"value": "50", "value_classification": "Neutral", "timestamp": "100"}]}) == [
        (100, "50", "Neutral"), (200, "40", "Fear")]
    assert parse_klines([[1700000000000, "1", "2", "0.5", "1.5", "10", 0]]) == [(1700000000, "1", "2", "0.5", "1.5", "10")]
    d, t, c = parse_llama({"totalDataChart": [[1, 5.0], [2, 6.0]], "total24h": 99, "change_1d": 1.5})
    assert d == [(1, 5.0), (2, 6.0)] and t == 99 and c == 1.5
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    os.makedirs(OUT, exist_ok=True)
    res = {}
    for name, fn in (("fng", do_fng), ("ETHUSDT", lambda: do_klines("ETHUSDT")), ("BTCUSDT", lambda: do_klines("BTCUSDT")),
                     ("dex_volume", do_llama), ("trending", do_trending)):
        try:
            res[name] = fn()
        except Exception as e:
            res[name] = "error_%s" % type(e).__name__
    text = "CONTEXT v1 new_rows=%s errors=%s" % (res, ERR[:5])
    print(text)
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as sf:
            sf.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
