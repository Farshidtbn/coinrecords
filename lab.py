#!/usr/bin/env python3
"""lab.py v1 (stdlib). Two modes:
  exits : backtest v1.3 on the 2024 on-chain data (laddered/dynamic exits, buyer filters, 2nd alerts,
          hour of day, normal vs STRESS fills)            -> reports/exits_report.txt
  paper : paper trading per market (network+DEX) on data/gt, thresholds per market -> reports/paper_report.txt
STRESS fill = buy at the HIGH of the entry minute and sell at the LOW of every exit minute (+1% slippage each side)."""
import bisect, datetime, os, statistics, sys
from collections import defaultdict

SIZE, GAS = 100.0, 3.0
# exit = (name, [(take_profit_gain, fraction)], [(gain_reached, trailing_drop)], hold_seconds)
EXITS = [
    ("hold4h", [], [], 14400),
    ("trail50", [], [(0, .5)], 86400),
    ("ladder 1/3@+50 1/3@+200 rest trail50", [(.5, 1/3), (2, 1/3)], [(0, .5)], 86400),
    ("half@+100 rest trail50", [(1, .5)], [(0, .5)], 86400),
    ("dyn trail 50/30/20", [], [(0, .5), (1, .3), (4, .2)], 86400),
]

def simulate(c, i0, ex, stress=False):
    """c = [(minute_ts, high, low, close)]; returns list of (fraction, sell_price)."""
    _, tps, trails, hold = ex
    pe = c[i0][1] if stress else c[i0][3]
    hwm, left, sells, taken = pe, 1.0, [], 0
    end = c[i0][0] + hold
    last = c[i0]
    for ts, h, l, cl in c[i0 + 1:]:
        if ts > end:
            break
        last = (ts, h, l, cl)
        drop = None
        for g, d in trails:
            if hwm >= pe * (1 + g):
                drop = d
        if drop is not None and cl <= hwm * (1 - drop):       # stop checked on close
            return sells + [(left, l if stress else cl)]
        while taken < len(tps) and h >= pe * (1 + tps[taken][0]):
            fr = min(left, tps[taken][1])
            sells.append((fr, l if stress else pe * (1 + tps[taken][0])))
            left -= fr
            taken += 1
        hwm = max(hwm, h)
    return sells + [(left, last[2] if stress else last[3])]

def stats(r):
    if not r:
        return None
    s = sorted(r)
    cut = max(1, len(s) // 100)
    return dict(n=len(r), win=100 * sum(x > 0 for x in r) / len(r), med=100 * statistics.median(r),
                mean=100 * sum(r) / len(r), pnl=SIZE * sum(r), rob=SIZE * sum(s[:-cut]),
                rug=100 * sum(x <= -.9 for x in r) / len(r), cap=SIZE * sum(min(x, 10) for x in r))

def line(s):
    return "n=%d win=%.0f%% median=%+.0f%% mean=%+.0f%% PnL=%+.0f$ robustPnL=%+.0f$ cap10xPnL=%+.0f$ rug=%.0f%%" % (
        s["n"], s["win"], s["med"], s["mean"], s["pnl"], s["rob"], s["cap"], s["rug"]) if s else "n=0"

def table(res, title, minn):
    """res[key] = [(t0, return)]; split 60/40 in time, rank by TRAIN robust PnL."""
    rows = []
    for k, v in res.items():
        v.sort()
        n = int(.6 * len(v))
        tr, te = stats([x for _, x in v[:n]]), stats([x for _, x in v[n:]])
        if tr and te and tr["n"] >= minn:
            rows.append((tr["cap"], k, tr, te))
    rows.sort(key=lambda x: x[0], reverse=True)
    L = ["", title, "configs=%d, positive cap10x PnL in BOTH halves=%d" % (
        len(rows), sum(a["cap"] > 0 and b["cap"] > 0 for _, _, a, b in rows))]
    for i, (_, k, a, b) in enumerate(rows[:20], 1):
        L += ["%2d. %s" % (i, k), "    TRAIN " + line(a), "    TEST  " + line(b)]
    return L if rows else L + ["not enough trades yet"]

def net_ret(sells, pe, value):
    """value(price) = net quote proceeds (USD) when selling the whole position at price."""
    out = sum(fr * value(px) for fr, px in sells)
    return (out - GAS * len(sells) - SIZE - GAS) / SIZE

def exits():
    import backtest as bt
    side = defaultdict(list)                       # token -> [(ts, is_buy)] for first trades
    import glob
    for f in sorted(glob.glob("data/chain/*.txt")):
        for ln in open(f, encoding="utf-8"):
            if ln[:2] == "K|":
                c = ln.split("|")
                side[c[1]].append((int(c[2]), c[4] == "buy"))
    toks, posts = bt.load_chain(), bt.load_posts()
    bad = set()                                   # tokens the own sell simulation flags at ENTRY (honeypot or loss >= 30%)
    sp = "data/safety/sellsim_2024.txt"
    if os.path.exists(sp):
        for ln in open(sp):
            c = ln.strip().split("|")
            if len(c) >= 3 and (c[1] == "2" or (c[1] == "0" and c[2] and float(c[2]) >= 30)):
                bad.add(c[0])
    by_pair, id_pair = defaultdict(list), {}
    for ln in open(bt.POSTS, encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if len(c) >= 16 and c[0] in posts and posts[c[0]][1] == "ATH":
            by_pair[c[4]].append(posts[c[0]][0])
            id_pair[c[0]] = c[4]
    res, second, hours = defaultdict(list), defaultdict(list), defaultdict(list)
    for tok, k in toks.items():
        row = posts.get(k.fid)
        lq = bt.liq_usd(k)
        if not row or row[1] != "ATH" or row[2] >= 3600 or not lq or lq < 3000:
            continue
        c = list(zip(k.cm, k.ch, k.cl, k.cc))
        p0 = bt.price_at(k, k.ts0)

        def trade(ets, ex, stress):
            i = bisect.bisect_right(k.cm, ets) - 1      # minute that contains the entry
            i = max(i, 0)
            pe = c[i][1] if stress else bt.price_at(k, ets)
            if not pe or pe <= 0 or k.cm[i] > ets + 600:
                return None
            cc = c if stress else c[:i] + [(k.cm[i], c[i][1], c[i][2], pe)] + c[i + 1:]
            val = lambda px: max(0.0, bt.value(k, pe, px, SIZE, 0, p0, bt.cumv_at(k, ets),
                                              bt.cumv_at(k, ets + 86400))[1] + SIZE) * (.98 if stress else 1)
            return net_ret(simulate(cc, i, ex, stress), pe, val)

        minl = ">=50k" if lq >= 50000 else "20-50k" if lq >= 20000 else "10-20k" if lq >= 10000 else "5-10k" if lq >= 5000 else "3-5k"
        for d in (12, 300):
            ets = k.ts0 + d
            buys = sum(1 for t, b in side.get(tok, []) if t <= ets and b)
            sold = any(not b for t, b in side.get(tok, []) if t <= ets)
            flt = [("all", True), ("buys>=10", buys >= 10), ("buys>=30", buys >= 30), ("has a seller", sold)]
            if bad:
                flt.append(("sell-sim ok", tok not in bad))
            for ex in EXITS:
                for stress in (False, True):
                    r = trade(ets, ex, stress)
                    if r is None:
                        continue
                    mode = "STRESS" if stress else "normal"
                    for fn, ok in flt:
                        if ok:
                            res[(mode, "liq %s delay %ds filter %s exit %s" % (minl, d, fn, ex[0]))].append((k.ts0, r))
                    if d == 300 and ex[0] == "trail50" and not stress:
                        h = datetime.datetime.fromtimestamp(ets, datetime.timezone.utc).hour
                        hours["UTC %02d-%02d" % (h // 4 * 4, h // 4 * 4 + 4)].append(r)
        later = sorted(t for t in by_pair.get(id_pair.get(k.fid), []) if t > posts[k.fid][0] + 300)
        if later:
            for ex in EXITS:
                for stress in (False, True):
                    r = trade(int(later[0]) + 60, ex, stress)
                    if r is not None:
                        second[("STRESS" if stress else "normal", "2nd ATH alert, +60s, exit " + ex[0])].append((k.ts0, r))
    L = ["EXITS REPORT (lab.py v1) - 2024 Ethereum data, fresh launches, liquidity >=3k, $100 per trade, gas $3",
         "Ranked by TRAIN cap10xPnL (no trade may count more than +1000%); TEST = last 40%. robustPnL = without best 1%.",
         "STRESS = worst price of the minute on entry and exit, plus 2% on proceeds. One 8-week bull sample.",
         "SOURCE: alerts of the OLD CoinRecords channel (2024-06-10 to 2024-08-03) + Ethereum on-chain data. Not the new channel.",
         "TRAPS TO REMEMBER: (1) 'liquidity' can be fake on launchpads/V4; (2) honeypot: buying works, selling does not; (3) huge FDV vs liquidity; (4) creator can pull liquidity/raise tax; (5) bots sandwich buys, real fill is worse than any chart; (6) one bull-market sample is not proof."]
    for mode in ("normal", "STRESS"):
        L += table({k[1]: v for k, v in res.items() if k[0] == mode}, "=== %s FILLS ===" % mode, 30)
        L += table({k[1]: v for k, v in second.items() if k[0] == mode}, "=== %s: SECOND ALERT ===" % mode, 20)
    L += ["", "=== HOUR OF DAY (delay 300s, trail50, all >=10k, whole period) ==="]
    L += ["%s: %s" % (h, line(stats(v))) for h, v in sorted(hours.items())]
    return L, "reports/exits_report.txt"

def paper():
    import glob
    gas = defaultdict(lambda: 0.3, {"eth": 3.0})
    pools, done, candles = {}, {}, defaultdict(list)
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and len(c) > 9:
            rl = float(c[21]) if len(c) > 21 and c[21] not in ("", "-1") else -1
            pools[(c[1], c[2])] = (int(c[4] or 0), int(c[5]), rl if rl >= 0 else float(c[6]), c[9])
        elif c[0] == "D" and len(c) > 5:
            done[(c[1], c[2])] = float(c[5])
    for f in sorted(glob.glob("data/gt/candles_*.txt")):
        for ln in open(f, encoding="utf-8"):
            c = ln.rstrip("\n").split("|")
            if c[0] == "C" and float(c[8]) >= 20:
                candles[(c[1], c[2])].append((int(c[3]), float(c[5]), float(c[6]), float(c[7])))
    global GAS
    res = defaultdict(list)
    used = 0
    for key, liq_end in done.items():
        if key not in pools:
            continue
        created, seen, liq, dex = pools[key]
        c = sorted(set(candles.get(key, [])))
        if seen - created > 1800 or not c:
            continue
        i = bisect.bisect_left([x[0] for x in c], seen)       # first trade minute AFTER we saw the pool
        if i >= len(c) or c[i][0] > seen + 1800:
            continue
        used += 1
        GAS = gas[key[0]]
        market = "%s/%s" % (key[0], dex)
        dead = 0 <= liq_end < 0.1 * liq
        for th in (3000, 5000, 10000, 20000, 50000):
            if liq < th:
                continue
            for ex in EXITS:
                for stress in (False, True):
                    pe = c[i][1] if stress else c[i][3]
                    slip = .96 if stress else .98
                    val = lambda px: SIZE * slip * px / pe
                    sells = simulate(c, i, ex, stress)
                    if dead and ex[0] == "hold4h" and c[-1][0] < c[i][0] + 14400:
                        sells = [(1.0, 0.0)]
                    k = "%s | %s | liq>=%d exit %s" % (market, "STRESS" if stress else "normal", th, ex[0])
                    res[k].append((seen, net_ret(sells, pe, val)))
    L = ["PAPER TRADING PER MARKET (lab.py v1) - $100 per trade, entry = first trade after OUR discovery",
         "usable pools=%d (candles exist for %d). Pool price only: V4/launchpad depth is NOT modelled." % (used, len(done)),
         "A market needs >=30 TRAIN and TEST trades before its numbers mean anything.",
         "SOURCE: our own live collector (data/gt), not the old channel.", "TRAPS TO REMEMBER: (1) 'liquidity' can be fake on launchpads/V4; (2) honeypot: buying works, selling does not; (3) huge FDV vs liquidity; (4) creator can pull liquidity/raise tax; (5) bots sandwich buys, real fill is worse than any chart; (6) one bull-market sample is not proof."]
    n = defaultdict(int)
    for k, v in res.items():
        if "liq>=8000 " in k and "normal" in k and "hold4h" in k:
            n[k.split(" |")[0]] = len(v)
    L += ["", "trades per market: " + ", ".join("%s=%d" % x for x in sorted(n.items(), key=lambda x: -x[1]))]
    for m, cnt in sorted(n.items(), key=lambda x: -x[1]):
        if cnt >= 8:
            L += table({k: v for k, v in res.items() if k.startswith(m + " |")},
                       "=== %s (%s) ===" % (m, "usable" if cnt >= 75 else "TOO FEW TRADES - information only"), 4)
    ok = []
    for m in n:
        for k, v in res.items():
            if k.startswith(m + " |") and "STRESS" in k and "liq>=20000" in k:
                v.sort(); h = int(.6 * len(v))
                a, b = stats([x for _, x in v[:h]]), stats([x for _, x in v[h:]])
                if a and b and a["n"] >= 30 and b["n"] >= 30 and a["cap"] > 0 and b["cap"] > 0:
                    ok.append(m)
    ok = sorted(set(ok))
    open("data/gt/alert_markets.txt", "w", encoding="utf-8").write("\n".join(ok) + ("\n" if ok else ""))
    L += ["", "MARKETS APPROVED FOR MAIN-CHANNEL ALERTS (>=30 TRAIN and >=30 TEST trades, positive in BOTH halves even with STRESS fills): " + (", ".join(ok) or "none yet")]
    return L, "reports/paper_report.txt"

def coverage():
    """Pools per network per day by liquidity tier, from what our collector recorded (real money side when known)."""
    import datetime
    tiers = (3000, 5000, 10000, 20000)
    day = defaultdict(lambda: [0, 0, 0, 0])
    span = defaultdict(lambda: [10 ** 12, 0])
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] != "P" or len(c) < 7:
            continue
        ts = int(c[4] or 0) or int(c[5])
        eff = float(c[21]) if len(c) > 21 and c[21] not in ("", "-1") else float(c[6])
        d = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%d")
        for i, t in enumerate(tiers):
            day[(c[1], d)][i] += eff >= t
        span[c[1]][0], span[c[1]][1] = min(span[c[1]][0], int(c[5])), max(span[c[1]][1], int(c[5]))
    L = ["COVERAGE: pools RECORDED per network per day, by liquidity tier (real money side x2 when known, else reported liquidity)",
         "Recorded is not created: gaps happen when more pools appear than we can read (see status.txt 'possible gaps').",
         "net | days | per day >=3k | >=5k | >=10k | >=20k | last seen (UTC)"]
    nets = sorted({k[0] for k in day}, key=lambda n: -sum(v[0] for k, v in day.items() if k[0] == n))
    for n in nets:
        ds = [v for k, v in day.items() if k[0] == n]
        L.append("%s | %d | %s | %s" % (n, len(ds), " | ".join("%.0f" % (sum(v[i] for v in ds) / len(ds)) for i in range(4)),
                                        datetime.datetime.fromtimestamp(span[n][1], datetime.timezone.utc).strftime("%m-%d %H:%M")))
    return L, "reports/coverage_report.txt"


def selftest():
    c = [(0, 1, 1, 1), (60, 2.2, 1.5, 2.0), (120, 2.0, 0.9, 1.0)]
    assert simulate(c, 0, EXITS[1]) == [(1.0, 1.0)]
    s = simulate(c, 0, EXITS[3])
    assert s == [(.5, 2.0), (.5, 1.0)], s
    assert simulate(c, 0, EXITS[1], True) == [(1.0, 0.9)]
    assert stats([1, -1])["n"] == 2
    print("selftest OK")

if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        L, out = exits() if "exits" in sys.argv else coverage() if "coverage" in sys.argv else paper()
        os.makedirs("reports", exist_ok=True)
        open(out, "w", encoding="utf-8").write("\n".join(L) + "\n")
        print("\n".join(L[:60]))
