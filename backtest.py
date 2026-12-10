#!/usr/bin/env python3
"""
backtest.py  v1.2  (stdlib only)

  --force  re-run even if no new data;  --max-tokens N  use only the first N tokens (time order)

Reads  data/coinrecords_posts.txt  (alerts) and  data/chain/*.txt  (on-chain swaps collected by
etherscan_collect.py) and simulates buying a fixed USD amount after the FIRST alert of every token.

Entry : channel-post time (what a follower of the channel could do) or on-chain event time
        (what an own bot could do) PLUS a delay (12 s ... 1 h). Price = last swap price before entry.
Exit  : after a fixed time (5 min ... 6 days) or at take-profit / stop-loss checked on 1-minute
        candles (exit one candle later, at that candle's close = gap/reaction included).
Costs : pool fee, price impact from V2 reserves (constant product), gas per swap, size sweep,
        minimum pool liquidity filter.
Check : trades are split in time (first 60% = train, last 40% = test). Configs are RANKED ON TRAIN and
        their TEST result is shown next to it, so an over-fitted winner is visible.

  python3 backtest.py --out reports/backtest_report.txt
  python3 backtest.py --selftest

Main assumptions (printed again in the report): ETH = 3400 USD (constant), V2 fee 0.3%, V3 fee 1% with
no depth information, V2 reserves follow sqrt(price) after the alert (no liquidity add/remove seen),
liquidity REMOVAL is not visible in swap data, so some rugs are hidden.
"""
import array
import bisect
import datetime
import glob
import math
import os
import sys
import time
from collections import defaultdict

POSTS = "data/coinrecords_posts.txt"
CHAIN = "data/chain"
ETH_USD = 3400.0
REACT = 12
MIN_VOL_USD = 20.0      # trades/candles with less quote volume than this are ignored for prices (dust)
FEE = {"v2": 0.003, "v3": 0.01}
BASIS = ("post", "event")
DELAYS = (12, 30, 60, 300, 900, 3600)
TIME_EXITS = (300, 900, 1800, 3600, 14400, 86400, 259200, 518400)
TPS = (0.5, 1.0, 3.0)
SLS = (0.2, 0.4, 0.6, None)
SIZES = (10, 25, 100, 500)
MINLIQ = (0, 5000, 10000, 20000, 50000)
GAS = (0.5, 3)          # 0.5 = cheap chain / cheap gas scenario, 3 = Ethereum-like
BASE = ("post", 60, ("T", 3600), 100, 5000, 3)      # basis, delay, exit, size, minliq, gas
GROUPS = ("A_fresh", "A_older", "B_dead", "B_recent")
GROUP_TXT = {
    "A_fresh": "first alert = ATH, previous low < 1 h earlier (fresh launch)",
    "A_older": "first alert = ATH, previous low >= 1 h earlier",
    "B_dead": "first alert = ATL, previous high >= 7 days earlier (dead token)",
    "B_recent": "first alert = ATL, previous high < 7 days earlier",
}
TRAILS = ((0.0, 0.2, None), (0.0, 0.3, None), (0.0, 0.5, None), (0.5, 0.25, 0.4), (1.0, 0.3, 0.4))
TRAIL_MAX_DELAY = 300     # trailing exits are simulated only for entries within 5 minutes
TRAIL_HORIZON = 86400
EXITS = ([("T", s) for s in TIME_EXITS] + [("P", tp, sl) for tp in TPS for sl in SLS]
         + [("R", a, t, sl) for (a, t, sl) in TRAILS])
BANDS = ((5000, 10000), (10000, 20000), (20000, 50000), (50000, 10 ** 12))
SIGS = (("event", 12, ("T", 1800)), ("event", 12, ("T", 14400)), ("post", 60, ("T", 3600)),
        ("event", 12, ("R", 0.0, 0.3, None)))


class Tok:
    __slots__ = ("tok", "pool", "kind", "quote", "dq", "db", "fid", "ts0", "rq", "kts", "kp",
                 "cm", "ch", "cl", "cc", "cvm", "cumb", "cums", "cumv", "rawc", "rawk")


def ex_name(e):
    if e[0] == "T":
        s = e[1]
        return "hold %s" % ("%dm" % (s // 60) if s < 3600 else "%dh" % (s // 3600) if s < 86400 else "%dd" % (s // 86400))
    if e[0] == "R":
        return "TRAIL(after +%d%%) %d%% below peak, initial SL%s" % (
            round(e[1] * 100), round(e[2] * 100), "-%d%%" % round(e[3] * 100) if e[3] else " none")
    return "TP+%d%% SL%s" % (round(e[1] * 100), "-%d%%" % round(e[2] * 100) if e[2] else " none")


def cfg_name(c):
    b, d, e, s, ml, g = c
    return "basis=%s delay=%ss exit=[%s] size=$%d minliq=$%d gas=$%d" % (b, d, ex_name(e), s, ml, g)


def load_chain():
    toks = {}
    for f in sorted(glob.glob(os.path.join(CHAIN, "*.txt"))):
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                t = ln[:2]
                if t == "T|":
                    c = ln.rstrip("\n").split("|")
                    k = Tok()
                    k.tok, k.pool, k.kind, k.quote = c[1], c[2], c[3], c[4]
                    k.dq, k.db, k.fid, k.ts0 = int(c[5]), int(c[6]), c[8], int(c[10])
                    k.rq = None if c[13] == "na" else float(c[13])
                    k.rawc, k.rawk = [], []
                    toks[c[1]] = k
                elif t == "K|":
                    c = ln.rstrip("\n").split("|")
                    k = toks.get(c[1])
                    if k is not None:
                        k.rawk.append((int(c[2]), float(c[3]), float(c[5])))      # ts, price, quote qty
                elif t == "C|":
                    c = ln.rstrip("\n").split("|")      # C|token|minute|open|high|low|close|buys|sells|vol
                    k = toks.get(c[1])
                    if k is not None:
                        k.rawc.append((int(c[2]), float(c[4]), float(c[5]), float(c[6]),
                                       int(c[7]), int(c[8]), float(c[9])))
    good, dropped = {}, 0
    for t, k in toks.items():
        minq = MIN_VOL_USD / (ETH_USD if k.quote == "WETH" else 1.0)
        k.kts = [x[0] for x in k.rawk if x[2] >= minq]
        k.kp = [x[1] for x in k.rawk if x[2] >= minq]
        k.cvm, k.cumb, k.cums, k.cumv = [], [0], [0], [0.0]
        k.cm, k.ch, k.cl, k.cc = [], [], [], []
        for m, h, l, cl_, b_, s_, v in k.rawc:
            k.cvm.append(m)
            k.cumb.append(k.cumb[-1] + b_)
            k.cums.append(k.cums[-1] + s_)
            k.cumv.append(k.cumv[-1] + v)
            if v >= minq:
                k.cm.append(m)
                k.ch.append(h)
                k.cl.append(l)
                k.cc.append(cl_)
        k.rawc = k.rawk = None
        if k.cm:
            good[t] = k
        else:
            dropped += 1
    load_chain.dropped = dropped
    return good


load_chain.dropped = 0


def load_posts():
    by_id = {}
    with open(POSTS, encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("#"):
                continue
            c = ln.rstrip("\n").split("|")
            if len(c) >= 16 and c[2] in ("ATH", "ATL"):
                try:
                    ts = datetime.datetime.fromisoformat(c[1]).timestamp()
                except ValueError:
                    continue
                by_id[c[0]] = (ts, c[2], int(c[11]), float(c[12]))
    return by_id


def price_at(k, t):
    kts = k.kts
    if kts and kts[0] <= t <= kts[-1]:
        return k.kp[bisect.bisect_right(kts, t) - 1]
    i = bisect.bisect_right(k.cm, t - 60) - 1
    if i >= 0 and (not kts or k.cm[i] + 60 >= kts[-1]):
        return k.cc[i]
    if kts and t >= kts[0]:
        return k.kp[-1]
    return k.cc[i] if i >= 0 else None


def scan(k, pe, entry_ts):
    """First candle index touching each take-profit / stop-loss level (None if never)."""
    cm, ch, cl = k.cm, k.ch, k.cl
    up = [pe * (1 + tp) for tp in TPS]
    dn = [pe * (1 - sl) for sl in SLS if sl]
    tph = [None] * len(up)
    slh = [None] * len(dn)
    left = len(up) + len(dn)
    for i in range(bisect.bisect_left(cm, entry_ts), len(cm)):
        h, l = ch[i], cl[i]
        for j in range(len(up)):
            if tph[j] is None and h >= up[j]:
                tph[j] = i
                left -= 1
        for j in range(len(dn)):
            if slh[j] is None and l <= dn[j]:
                slh[j] = i
                left -= 1
        if left == 0:
            break
    return tph, slh


def scan_trail(k, pe, entry_ts, act, trail, sl):
    """Index of the candle where a trailing stop is hit (None if not within the horizon)."""
    cm, ch, cl = k.cm, k.ch, k.cl
    hwm, active = pe, act <= 0
    stop_sl = pe * (1 - sl) if sl else None
    end = entry_ts + TRAIL_HORIZON
    for i in range(bisect.bisect_left(cm, entry_ts), len(cm)):
        if cm[i] > end:
            break
        stop = hwm * (1 - trail) if active else stop_sl
        if stop is not None and cl[i] <= stop:
            return i
        if ch[i] > hwm:
            hwm = ch[i]
        if not active and hwm >= pe * (1 + act):
            active = True
    return None


def exit_price(k, pe, entry_ts, ex, scanned):
    """(price, exit time) of the chosen exit rule."""
    if ex[0] == "T":
        t = entry_ts + ex[1]
        return price_at(k, t), t
    if ex[0] == "R":
        i = scan_trail(k, pe, entry_ts, ex[1], ex[2], ex[3])
        if i is None:
            t = entry_ts + TRAIL_HORIZON
            return price_at(k, t), t
        return k.cc[i], k.cm[i] + 60 + REACT
    tph, slh = scanned
    ti = tph[TPS.index(ex[1])]
    si = slh[[s for s in SLS if s].index(ex[2])] if ex[2] else None
    if ti is None and si is None:
        return k.cc[-1], k.cm[-1] + 60
    i = si if (si is not None and (ti is None or si <= ti)) else ti
    return k.cc[i], k.cm[i] + 60 + REACT


def cumv_at(k, t):
    """Total quote volume traded before time t (upper bound for net pool inflow)."""
    return k.cumv[bisect.bisect_right(k.cvm, t - 60)]


def value(k, pe, px, size, gas, p0, cv_e=0.0, cv_x=0.0):
    """Net return and PnL (USD) of one round trip. Proceeds can never exceed the pool's quote reserve,
    which is bounded by the initial reserve plus all quote volume ever traded (cv_*)."""
    qusd = ETH_USD if k.quote == "WETH" else 1.0
    f = FEE[k.kind]
    dx = size / qusd * (1 - f)
    if k.kind == "v2" and k.rq and p0 and p0 > 0 and pe > 0:
        rq = min(k.rq * math.sqrt(pe / p0), k.rq + cv_e)
        n = (rq / pe) * dx / (rq + dx)
        if px and px > 0:
            rqx = min(k.rq * math.sqrt(px / p0), k.rq + cv_x)
            nn = n * (1 - f)
            qout = rqx * nn / (rqx / px + nn)
        else:
            qout = 0.0
    else:
        n = dx / pe
        qout = n * (1 - f) * px if px and px > 0 else 0.0
        qout = min(qout, cv_x)               # no reserve information: cannot take out more than ever traded
    net = max(0.0, qout * qusd - gas)
    pnl = net - size - gas
    return pnl / size, pnl


def liq_usd(k):
    if k.kind != "v2" or not k.rq:
        return None
    return 2 * k.rq * (ETH_USD if k.quote == "WETH" else 1.0)


def new_stat():
    return [array.array("d"), 0.0]


def run(trades, stats, cutoff):
    """trades: list of (group, Tok, post_ts). Fills stats[(group, split, cfg)]."""
    for grp, k, post_ts in trades:
        split = "train" if k.ts0 <= cutoff[grp] else "test"
        p0 = price_at(k, k.ts0)
        lq = liq_usd(k)
        for basis in BASIS:
            t0 = max(post_ts, k.ts0) if basis == "post" else k.ts0
            for d in DELAYS:
                ets = t0 + d
                pe = price_at(k, ets)
                if not pe or pe <= 0:
                    continue
                sc = None
                for ex in EXITS:
                    if ex[0] == "R" and d > TRAIL_MAX_DELAY:
                        continue
                    if ex[0] == "P" and sc is None:
                        sc = scan(k, pe, ets)
                    px, xts = exit_price(k, pe, ets, ex, sc)
                    if px is None:
                        continue
                    cv_e, cv_x = cumv_at(k, ets), cumv_at(k, xts)
                    for size in SIZES:
                        for ml in MINLIQ:
                            if ml and (lq is None or lq < ml):
                                continue
                            for gas in GAS:
                                r, pnl = value(k, pe, px, size, gas, p0, cv_e, cv_x)
                                s = stats.get((grp, split, (basis, d, ex, size, ml, gas)))
                                if s is None:
                                    s = stats[(grp, split, (basis, d, ex, size, ml, gas))] = new_stat()
                                s[0].append(r)
                                s[1] += pnl


def merged_arr(stats, grp, cfg):
    arr = array.array("d")
    for sp in ("train", "test"):
        st = stats.get((grp, sp, cfg))
        if st:
            arr.extend(st[0])
    return arr


BUCKETS = ((-10.0, -0.9, "loss >= 90% (rug-like)"), (-0.9, -0.5, "loss 50-90%"), (-0.5, 0.0, "loss 0-50%"),
           (0.0, 0.5, "gain 0-50%"), (0.5, 1.0, "gain 50-100%"), (1.0, 3.0, "gain 100-300%"),
           (3.0, 10.0, "gain 300-1000%"), (10.0, 1e12, "gain > 1000%"))


def bucket_lines(arr, size, title):
    n = len(arr)
    out = ["    " + title + " (n=%d)" % n]
    if not n:
        return out
    tot = sum(arr) * size
    for lo, hi, name in BUCKETS:
        sel = [x for x in arr if (lo < x <= hi) or (lo <= -10 and x <= hi)]
        pnl = sum(sel) * size
        share = "%+.0f%%" % (100.0 * pnl / tot) if tot > 0 else "n/a"
        out.append("      %-26s trades=%5d (%4.1f%%)  PnL=%+9.0f$  share of total profit=%s" % (
            name, len(sel), 100.0 * len(sel) / n, pnl, share))
    return out


def run_bands(trades, bstats, binfo, cutoff):
    """A_fresh only: results by liquidity band for the main signals, several sizes and gas levels."""
    for grp, k, post_ts in trades:
        lq = liq_usd(k)
        if lq is None:
            continue
        band = None
        for i, (lo, hi) in enumerate(BANDS):
            if lo <= lq < hi:
                band = i
        if band is None:
            continue
        rq_usd = lq / 2.0
        binfo.setdefault(band, []).append((lq, 0.01 / 0.99 * rq_usd, 0.02 / 0.98 * rq_usd))
        p0 = price_at(k, k.ts0)
        sc = None
        for (basis, d, ex) in SIGS:
            ets = (max(post_ts, k.ts0) if basis == "post" else k.ts0) + d
            pe = price_at(k, ets)
            if not pe or pe <= 0:
                continue
            px, xts = exit_price(k, pe, ets, ex, None)
            if px is None:
                continue
            cv_e, cv_x = cumv_at(k, ets), cumv_at(k, xts)
            for size in (10, 100, 500):
                for gas in GAS:
                    r, _ = value(k, pe, px, size, gas, p0, cv_e, cv_x)
                    bstats.setdefault((band, (basis, d, ex), size, gas), array.array("d")).append(r)


def extra_report(stats, bstats, binfo, trades_by_grp):
    L = []
    g = "A_fresh"
    if not trades_by_grp.get(g):
        return L
    L.append("#" * 78)
    L.append("EXTRA ANALYSIS FOR GROUP A_fresh (the only group with a candidate edge)")
    sig = [c for c in SIGS]
    L.append("")
    L.append("1) LIQUIDITY CURVE at size=$100 gas=$3 (all trades, train+test):")
    for (basis, d, ex) in sig:
        L.append("   signal: basis=%s delay=%ss exit=[%s]" % (basis, d, ex_name(ex)))
        for ml in MINLIQ:
            m = merge(stats, g, (basis, d, ex, 100, ml, 3))
            L.append("     minliq=$%-6d %s" % (ml, fmt(m)))
    L.append("")
    L.append("2) ALL EXIT RULES for entry event+12s, size=$100, minliq=$5000, gas=$3 (sorted by robust profit):")
    rows = []
    for ex in EXITS:
        m = merge(stats, g, ("event", 12, ex, 100, 5000, 3))
        if m:
            rows.append((m["rpnl"], ex, m))
    rows.sort(key=lambda r: -r[0])
    for _, ex, m in rows:
        L.append("   %-62s %s" % (ex_name(ex), fmt(m)))
    L.append("")
    L.append("3) SAME with minliq=$20000 (small sample; high-liquidity launches):")
    rows = []
    for ex in EXITS:
        m = merge(stats, g, ("event", 12, ex, 100, 20000, 3))
        if m:
            rows.append((m["rpnl"], ex, m))
    rows.sort(key=lambda r: -r[0])
    for _, ex, m in rows[:12]:
        L.append("   %-62s %s" % (ex_name(ex), fmt(m)))
    L.append("")
    L.append("4) SIZE AND GAS (entry event+12s, exit hold 30m), by minimum liquidity:")
    for ml in (5000, 20000):
        for gas in GAS:
            for size in SIZES:
                m = merge(stats, g, ("event", 12, ("T", 1800), size, ml, gas))
                L.append("   minliq=$%-6d gas=$%-4s size=$%-4d %s" % (ml, gas, size, fmt(m)))
    L.append("")
    L.append("5) DISTRIBUTION OF OUTCOMES (who makes the profit):")
    for ex, ml in ((("T", 1800), 5000), (("T", 14400), 5000), (("T", 1800), 20000), (("T", 14400), 20000)):
        arr = merged_arr(stats, g, ("event", 12, ex, 100, ml, 3))
        L += bucket_lines(arr, 100, "event+12s exit=[%s] size=$100 minliq=$%d gas=$3" % (ex_name(ex), ml))
    L.append("")
    L.append("6) CAPACITY BY POOL LIQUIDITY BAND (liquidity at the alert; max size = entry price impact <= 1% / 2%):")
    for i, (lo, hi) in enumerate(BANDS):
        info = binfo.get(i, [])
        if not info:
            continue
        liqs = sorted(x[0] for x in info)
        m1 = sorted(x[1] for x in info)
        m2 = sorted(x[2] for x in info)
        L.append("   band $%d-%s: tokens=%d median_liquidity=$%.0f | median max size for 1%% impact=$%.0f, 2%% impact=$%.0f" % (
            lo, "inf" if hi > 10 ** 11 else str(hi), len(info), liqs[len(liqs) // 2], m1[len(m1) // 2], m2[len(m2) // 2]))
        for (basis, d, ex) in sig:
            for size in (10, 100, 500):
                for gas in GAS:
                    a = bstats.get((i, (basis, d, ex), size, gas))
                    if a:
                        mm = metrics(a, sum(a) * size, size)
                        L.append("      %s %ss [%s] size=$%d gas=$%s: n=%d win=%.0f%% median=%+.0f%% trimmed=%+.0f%% robustPnL=%+.0f$ rug=%.0f%%" % (
                            basis, d, ex_name(ex), size, gas, mm["n"], mm["win"], mm["med"], mm["tmean"], mm["rpnl"], mm["rug"]))
    L.append("")
    return L


def metrics(arrs, pnl, size=100):
    n = len(arrs)
    if n == 0:
        return None
    srt = sorted(arrs)
    k = max(1, int(math.ceil(0.01 * n)))
    body = srt[:-k] if n > k else srt
    return {"n": n, "win": 100.0 * sum(1 for x in arrs if x > 0) / n, "mean": 100.0 * sum(arrs) / n,
            "med": 100.0 * srt[n // 2], "p25": 100.0 * srt[n // 4], "p75": 100.0 * srt[(3 * n) // 4],
            "pnl": pnl, "rug": 100.0 * sum(1 for x in arrs if x <= -0.9) / n,
            "big": 100.0 * sum(1 for x in arrs if x >= 1.0) / n,
            "tmean": 100.0 * sum(body) / len(body), "rpnl": size * sum(body),
            "top1": (100.0 * sum(srt[-k:]) / sum(arrs)) if sum(arrs) > 0 else 0.0}


def merge(stats, grp, cfg, splits=("train", "test")):
    arr, pnl = array.array("d"), 0.0
    for sp in splits:
        s = stats.get((grp, sp, cfg))
        if s:
            arr.extend(s[0])
            pnl += s[1]
    return metrics(arr, pnl, cfg[3])


def fmt(m):
    if not m:
        return "n=0"
    return ("n=%d win=%.0f%% median=%+.1f%% [p25 %+.0f%% p75 %+.0f%%] mean=%+.1f%% trimmed-mean(-top1%%)=%+.1f%% "
            "PnL=%+.0f$ robustPnL=%+.0f$ rug=%.0f%% big(+100%%)=%.1f%% top1%%-share=%.0f%%") % (
        m["n"], m["win"], m["med"], m["p25"], m["p75"], m["mean"], m["tmean"], m["pnl"], m["rpnl"],
        m["rug"], m["big"], m["top1"])


def report(stats, trades_by_grp, toks, lags, out, extra=None):
    L = []
    L.append("BACKTEST REPORT v1.2  (plain text; ranked by robust profit)")
    L.append("=" * 78)
    kinds = defaultdict(int)
    quotes = defaultdict(int)
    resna = 0
    for k in toks.values():
        kinds[k.kind] += 1
        quotes[k.quote] += 1
        resna += 1 if (k.kind == "v2" and not k.rq) else 0
    L.append("SIGNATURE tokens=%d files=%d" % (len(toks), len(glob.glob(os.path.join(CHAIN, "*.txt")))))
    L.append("tokens dropped (no trade >= $%d): %d" % (MIN_VOL_USD, load_chain.dropped))
    L.append("DATA: tokens with on-chain data=%d | pools %s | quote %s | V2 without reserves=%d" % (
        len(toks), dict(kinds), dict(quotes), resna))
    if lags:
        lags = sorted(lags)
        q = lambda p: lags[int(p * (len(lags) - 1))]
        L.append("CHANNEL LAG (post time minus on-chain event time, seconds): p10=%d median=%d p90=%d" % (
            q(0.1), q(0.5), q(0.9)))
    L.append("v1.2 EXTRAS: sizes $10-$500, cheap-gas scenario ($0.5), trailing stops, liquidity curve, outcome distribution, capacity by liquidity band. v1.1 FIXES: prices from trades below $%d quote volume are ignored (dust); pool reserves are capped by "
             "initial reserve + all volume traded, so proceeds can never exceed what the pool could pay; lists are "
             "ranked by ROBUST profit (best 1%% of trades removed)." % MIN_VOL_USD)
    L.append("ASSUMPTIONS: ETH=%d USD constant; fee V2 0.3%% / V3 1%%; V2 impact from reserves at the alert,"
             " scaled by sqrt(price); V3 and unknown reserves = no depth info; reaction %ds on TP/SL;"
             " liquidity removal NOT visible; each token traded once (first alert)." % (ETH_USD, REACT))
    L.append("RANKING: configs ranked on TRAIN (first 60% of tokens in time); TEST (last 40%) shown next to it.")
    L.append("rug = trades losing >= 90%; big = trades gaining >= +100%. Gas is included, so a total loss can be a little below -100%. Past results do not guarantee the future.")
    L.append("")
    for grp in GROUPS:
        tr = trades_by_grp.get(grp, [])
        L.append("#" * 78)
        L.append("GROUP %s: %s | tokens=%d" % (grp, GROUP_TXT[grp], len(tr)))
        cfgs = set(c for (g, sp, c) in stats if g == grp and sp == "train")
        bs, bml, bg = BASE[3], BASE[4], BASE[5]
        rows = []
        pos_both = tot_both = 0
        for c in cfgs:
            if (c[3], c[4], c[5]) != (bs, bml, bg):
                continue
            mt = merge(stats, grp, c, ("train",))
            ms = merge(stats, grp, c, ("test",))
            if mt and mt["n"] >= 50:
                rows.append((mt["rpnl"], c, mt, ms))
                if ms and ms["n"] >= 30:
                    tot_both += 1
                    pos_both += 1 if (mt["rpnl"] > 0 and ms["rpnl"] > 0) else 0
        rows.sort(key=lambda r: -r[0])
        if not rows:
            L.append("  not enough trades in this group yet")
            L.append("")
            continue
        L.append("  signal configs (basis x delay x exit) at baseline costs size=$%d minliq=$%d gas=$%d, >=50 train trades: %d" % (
            bs, bml, bg, len(rows)))
        L.append("  profitable on BOTH train and test: %d of %d (a high count suggests a real effect, a low one suggests luck)" % (
            pos_both, tot_both))
        L.append("  TOP 15 BY TRAIN ROBUST PROFIT (total PnL after removing the best 1% of trades), then TEST:")
        for i, (_, c, mt, ms) in enumerate(rows[:15], 1):
            L.append("   %2d. basis=%s delay=%ss exit=[%s]" % (i, c[0], c[1], ex_name(c[2])))
            L.append("       TRAIN %s" % fmt(mt))
            L.append("       TEST  %s" % fmt(ms))
        pr = [r for r in rows if r[3] and r[3]["n"] >= 30]
        pr.sort(key=lambda r: -r[3]["rpnl"])
        L.append("  BEST 5 ON TEST ONLY (information only; picking on test is NOT valid evidence):")
        for i, (_, c, mt, ms) in enumerate(pr[:5], 1):
            L.append("   %d. basis=%s delay=%ss exit=[%s] | TEST %s" % (i, c[0], c[1], ex_name(c[2]), fmt(ms)))
        L.append("  COST GRID for the 3 best train signal configs (size x min liquidity x gas), train / test:")
        for _, c, mt, ms in rows[:3]:
            L.append("   signal: basis=%s delay=%ss exit=[%s]" % (c[0], c[1], ex_name(c[2])))
            for size in SIZES:
                for ml in (0, 5000, 20000):
                    for gas in GAS:
                        cc = (c[0], c[1], c[2], size, ml, gas)
                        a1, a2 = merge(stats, grp, cc, ("train",)), merge(stats, grp, cc, ("test",))
                        if a1:
                            L.append("     size=$%d minliq=$%d gas=$%d | TRAIN n=%d median=%+.1f%% trimmed=%+.1f%% robustPnL=%+.0f$ | TEST n=%d median=%+.1f%% trimmed=%+.1f%% robustPnL=%+.0f$" % (
                                size, ml, gas, a1["n"], a1["med"], a1["tmean"], a1["rpnl"],
                                a2["n"] if a2 else 0, a2["med"] if a2 else 0.0, a2["tmean"] if a2 else 0.0,
                                a2["rpnl"] if a2 else 0.0))
        hl = []
        for c in cfgs:
            if (c[3], c[4], c[5]) != (bs, 20000, bg):
                continue
            mt = merge(stats, grp, c, ("train",))
            ms = merge(stats, grp, c, ("test",))
            if mt and mt["n"] >= 30:
                hl.append((mt["rpnl"], c, mt, ms))
        hl.sort(key=lambda r: -r[0])
        if hl:
            L.append("  HIGH-LIQUIDITY FOCUS (minliq=$20000, >=30 train trades): top 8 by train robust profit, then TEST:")
            for i, (_, c, mt, ms) in enumerate(hl[:8], 1):
                L.append("   %d. basis=%s delay=%ss exit=[%s]" % (i, c[0], c[1], ex_name(c[2])))
                L.append("       TRAIN %s" % fmt(mt))
                L.append("       TEST  %s" % fmt(ms))
        L.append("  BASELINE %s" % cfg_name(BASE))
        L.append("       ALL   %s" % fmt(merge(stats, grp, BASE)))
        L.append("  ONE-FACTOR (others at baseline), all trades:")
        factors = [("basis", 0, BASIS), ("delay", 1, DELAYS), ("exit", 2, EXITS), ("size", 3, SIZES),
                   ("minliq", 4, MINLIQ), ("gas", 5, GAS)]
        for name, pos, vals in factors:
            L.append("   by %s:" % name)
            res = []
            for v in vals:
                c = list(BASE)
                c[pos] = v
                m = merge(stats, grp, tuple(c))
                if m:
                    res.append((m["rpnl"], v, m))
            res.sort(key=lambda r: -r[0])
            for _, v, m in res[:8 if name == "exit" else 99]:
                label = ex_name(v) if name == "exit" else str(v)
                L.append("     %-18s %s" % (label, fmt(m)))
        L.append("")
    if extra:
        L += extra
    L.append("END OF REPORT")
    text = "\n".join(L)
    if os.path.dirname(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text[:3000])
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as sf:
            sf.write("```\n" + text[:6000] + "\n```\n")


def sells_before(k, ts):
    i = bisect.bisect_right(k.cvm, ts - 60)
    return k.cums[i], k.cumb[i]


def selftest():
    k = Tok()
    k.tok, k.pool, k.kind, k.quote, k.dq, k.db, k.fid, k.ts0, k.rq = "t", "p", "v3", "WETH", 18, 18, "1", 1000, None
    k.kts, k.kp = [1000], [1.0]
    k.cm, k.ch, k.cl, k.cc = [1020, 1080], [1.2, 1.6], [0.9, 1.1], [1.1, 1.5]
    k.cvm, k.cumb, k.cums, k.cumv = [1020, 1080], [0, 1, 2], [0, 0, 1], [0.0, 0.5, 1.0]
    assert price_at(k, 1005) == 1.0
    tph, slh = scan(k, 1.0, 1020)
    assert tph == [1, None, None], tph
    assert slh == [None, None, None], slh
    assert exit_price(k, 1.0, 1020, ("P", 0.5, 0.2), (tph, slh)) == (1.5, 1080 + 60 + REACT)
    assert exit_price(k, 1.0, 1020, ("P", 3.0, None), (tph, slh)) == (1.5, 1140)   # never triggers -> last close
    # V3 round trip: ret = 2*(1-f)^2 - 1 when the pool had enough traded volume to pay
    r, pnl = value(k, 1.0, 2.0, 100, 0, 1.0, 0.0, 1e9)
    assert abs(r - (2 * (1 - 0.01) ** 2 - 1)) < 1e-9, r
    # NEW: absurd exit price but almost no volume traded -> proceeds are capped by the volume (no fantasy profit)
    r_cap, _ = value(k, 1.0, 1e9, 100, 0, 1.0, 0.0, 0.01)
    assert r_cap < 0.0, r_cap
    # V2 with huge reserves behaves like fee-only
    k.kind, k.rq = "v2", 1e9
    r2, _ = value(k, 1.0, 2.0, 100, 0, 1.0, 0.0, 1e9)
    assert abs(r2 - (2 * (1 - 0.003) ** 2 - 1)) < 1e-3, r2
    # V2 small pool: price x1e6 artifact cannot pay more than reserve + volume
    k.rq = 10.0
    r3, p3 = value(k, 1.0, 1e6, 100, 0, 1.0, 0.0, 5.0)
    assert p3 < 15.0 * 3400, p3                       # <= 15 ETH ever in the pool
    # total loss: gas is paid on entry only
    r4, p4 = value(k, 1.0, 0.0, 100, 5, 1.0)
    assert abs(p4 + 105) < 1e-9, p4
    assert sells_before(k, 1100) == (0, 1) and sells_before(k, 1200) == (1, 2)
    # trailing stop: peak 2.0, stop at 1.4, third candle low 1.2 -> exit on candle index 2
    t = Tok()
    t.cm, t.ch, t.cl, t.cc = [60, 120, 180], [1.5, 2.0, 1.8], [0.9, 1.4, 1.2], [1.4, 1.9, 1.3]
    assert scan_trail(t, 1.0, 0, 0.0, 0.3, None) == 2
    assert scan_trail(t, 1.0, 0, 0.0, 0.8, None) is None            # 80% trail never hit
    assert scan_trail(t, 1.0, 0, 0.5, 0.25, 0.05) == 0              # initial SL -5% hit first (low 0.9)
    r_, p_ = bucket_lines(array.array("d", [-1.0, 0.2, 2.0]), 100, "x")[1:3]
    assert "trades=    1" in r_ and "trades=    0" not in r_
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    out = "reports/backtest_report.txt"
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]
    limit = 10 ** 9
    if "--max-tokens" in sys.argv:
        limit = int(sys.argv[sys.argv.index("--max-tokens") + 1])
    t0 = time.time()
    toks = load_chain()
    posts = load_posts()
    print("chain tokens=%d posts=%d load_s=%.0f" % (len(toks), len(posts), time.time() - t0))
    sig = "SIGNATURE tokens=%d files=%d" % (len(toks), len(glob.glob(os.path.join(CHAIN, "*.txt"))))
    if "--force" not in sys.argv and os.path.exists(out):
        with open(out, encoding="utf-8") as fh:
            head = [fh.readline() for _ in range(4)]
        if any(h.strip() == sig for h in head):
            print("No new data since the last report (%s). Nothing to do." % sig)
            return
    trades_by_grp, lags = defaultdict(list), []
    for tk in sorted(toks.values(), key=lambda x: x.ts0)[:limit]:
        row = posts.get(tk.fid)
        if not row:
            continue
        post_ts, kind, age, _fdv = row
        lags.append(int(post_ts - tk.ts0))
        if kind == "ATH":
            grp = "A_fresh" if age < 3600 else "A_older"
        else:
            grp = "B_dead" if age >= 7 * 86400 else "B_recent"
        trades_by_grp[grp].append((grp, tk, post_ts))
    cutoff = {}
    for grp, tr in trades_by_grp.items():
        ts = sorted(t[1].ts0 for t in tr)
        cutoff[grp] = ts[int(0.6 * (len(ts) - 1))] if ts else 0
    stats = {}
    allt = [t for g in GROUPS for t in trades_by_grp.get(g, [])]
    for i in range(0, len(allt), 500):
        run(allt[i:i + 500], stats, cutoff)
        print("simulated %d/%d trades, %.0fs" % (min(i + 500, len(allt)), len(allt), time.time() - t0))
    bstats, binfo = {}, {}
    run_bands(trades_by_grp.get("A_fresh", []), bstats, binfo, cutoff)
    extra = extra_report(stats, bstats, binfo, trades_by_grp)
    report(stats, trades_by_grp, toks, lags, out, extra)
    print("done in %.0fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
