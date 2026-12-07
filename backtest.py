#!/usr/bin/env python3
"""
backtest.py  v1  (stdlib only)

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
FEE = {"v2": 0.003, "v3": 0.01}
BASIS = ("post", "event")
DELAYS = (12, 30, 60, 300, 900, 3600)
TIME_EXITS = (300, 900, 1800, 3600, 14400, 86400, 259200, 518400)
TPS = (0.5, 1.0, 3.0)
SLS = (0.2, 0.4, 0.6, None)
SIZES = (25, 100, 500)
MINLIQ = (0, 5000, 20000)
GAS = (3, 10)
BASE = ("post", 60, ("T", 3600), 100, 5000, 3)      # basis, delay, exit, size, minliq, gas
GROUPS = ("A_fresh", "A_older", "B_dead", "B_recent")
GROUP_TXT = {
    "A_fresh": "first alert = ATH, previous low < 1 h earlier (fresh launch)",
    "A_older": "first alert = ATH, previous low >= 1 h earlier",
    "B_dead": "first alert = ATL, previous high >= 7 days earlier (dead token)",
    "B_recent": "first alert = ATL, previous high < 7 days earlier",
}
EXITS = [("T", s) for s in TIME_EXITS] + [("P", tp, sl) for tp in TPS for sl in SLS]


class Tok:
    __slots__ = ("tok", "pool", "kind", "quote", "dq", "db", "fid", "ts0", "rq", "kts", "kp",
                 "cm", "ch", "cl", "cc", "cumb", "cums")


def ex_name(e):
    if e[0] == "T":
        s = e[1]
        return "hold %s" % ("%dm" % (s // 60) if s < 3600 else "%dh" % (s // 3600) if s < 86400 else "%dd" % (s // 86400))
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
                    k.kts, k.kp = [], []
                    k.cm, k.ch, k.cl, k.cc, k.cumb, k.cums = [], [], [], [], [0], [0]
                    toks[c[1]] = k
                elif t == "K|":
                    c = ln.rstrip("\n").split("|")
                    k = toks.get(c[1])
                    if k is not None:
                        k.kts.append(int(c[2]))
                        k.kp.append(float(c[3]))
                elif t == "C|":
                    c = ln.rstrip("\n").split("|")
                    k = toks.get(c[1])
                    if k is not None:
                        k.cm.append(int(c[2]))
                        k.ch.append(float(c[4]))      # C|token|minute|open|high|low|close|buys|sells|vol
                        k.cl.append(float(c[5]))
                        k.cc.append(float(c[6]))
                        k.cumb.append(k.cumb[-1] + int(c[7]))
                        k.cums.append(k.cums[-1] + int(c[8]))
    return {t: k for t, k in toks.items() if k.cm}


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


def exit_price(k, pe, entry_ts, ex, scanned):
    if ex[0] == "T":
        return price_at(k, entry_ts + ex[1])
    tph, slh = scanned
    ti = tph[TPS.index(ex[1])]
    si = slh[[s for s in SLS if s].index(ex[2])] if ex[2] else None
    if ti is None and si is None:
        return k.cc[-1]
    if si is not None and (ti is None or si <= ti):
        return k.cc[si]
    return k.cc[ti]


def value(k, pe, px, size, gas, p0):
    """Net return and PnL (USD) of one round trip."""
    qusd = ETH_USD if k.quote == "WETH" else 1.0
    f = FEE[k.kind]
    dx = size / qusd * (1 - f)
    if k.kind == "v2" and k.rq and p0 and p0 > 0 and pe > 0:
        rq = k.rq * math.sqrt(pe / p0)
        n = (rq / pe) * dx / (rq + dx)
        if px and px > 0:
            rqx = k.rq * math.sqrt(px / p0)
            nn = n * (1 - f)
            qout = rqx * nn / (rqx / px + nn)
        else:
            qout = 0.0
    else:
        n = dx / pe
        qout = n * (1 - f) * px if px and px > 0 else 0.0
    net = max(0.0, qout * qusd - gas)
    pnl = net - size - gas
    return pnl / size, pnl


def liq_usd(k):
    if k.kind != "v2" or not k.rq:
        return None
    return 2 * k.rq * (ETH_USD if k.quote == "WETH" else 1.0)


def new_stat():
    return [array.array("f"), 0.0]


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
                    if ex[0] == "P" and sc is None:
                        sc = scan(k, pe, ets)
                    px = exit_price(k, pe, ets, ex, sc)
                    if px is None:
                        continue
                    for size in SIZES:
                        for ml in MINLIQ:
                            if ml and (lq is None or lq < ml):
                                continue
                            for gas in GAS:
                                r, pnl = value(k, pe, px, size, gas, p0)
                                s = stats.get((grp, split, (basis, d, ex, size, ml, gas)))
                                if s is None:
                                    s = stats[(grp, split, (basis, d, ex, size, ml, gas))] = new_stat()
                                s[0].append(r)
                                s[1] += pnl


def metrics(arrs, pnl):
    n = len(arrs)
    if n == 0:
        return None
    srt = sorted(arrs)
    return {"n": n, "win": 100.0 * sum(1 for x in arrs if x > 0) / n, "mean": 100.0 * sum(arrs) / n,
            "med": 100.0 * srt[n // 2], "pnl": pnl, "rug": 100.0 * sum(1 for x in arrs if x <= -0.9) / n,
            "big": 100.0 * sum(1 for x in arrs if x >= 1.0) / n}


def merge(stats, grp, cfg, splits=("train", "test")):
    arr, pnl = array.array("f"), 0.0
    for sp in splits:
        s = stats.get((grp, sp, cfg))
        if s:
            arr.extend(s[0])
            pnl += s[1]
    return metrics(arr, pnl)


def fmt(m):
    if not m:
        return "n=0"
    return "n=%d win=%.0f%% mean=%+.1f%% med=%+.1f%% PnL=%+.0f$ rug=%.0f%% big(+100%%)=%.1f%%" % (
        m["n"], m["win"], m["mean"], m["med"], m["pnl"], m["rug"], m["big"])


def report(stats, trades_by_grp, toks, lags, out):
    L = []
    L.append("BACKTEST REPORT v1  (plain text; ranked by profit)")
    L.append("=" * 78)
    kinds = defaultdict(int)
    quotes = defaultdict(int)
    resna = 0
    for k in toks.values():
        kinds[k.kind] += 1
        quotes[k.quote] += 1
        resna += 1 if (k.kind == "v2" and not k.rq) else 0
    L.append("SIGNATURE tokens=%d files=%d" % (len(toks), len(glob.glob(os.path.join(CHAIN, "*.txt")))))
    L.append("DATA: tokens with on-chain data=%d | pools %s | quote %s | V2 without reserves=%d" % (
        len(toks), dict(kinds), dict(quotes), resna))
    if lags:
        lags = sorted(lags)
        q = lambda p: lags[int(p * (len(lags) - 1))]
        L.append("CHANNEL LAG (post time minus on-chain event time, seconds): p10=%d median=%d p90=%d" % (
            q(0.1), q(0.5), q(0.9)))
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
                rows.append((mt["pnl"], c, mt, ms))
                if ms and ms["n"] >= 30:
                    tot_both += 1
                    pos_both += 1 if (mt["pnl"] > 0 and ms["pnl"] > 0) else 0
        rows.sort(key=lambda r: -r[0])
        if not rows:
            L.append("  not enough trades in this group yet")
            L.append("")
            continue
        L.append("  signal configs (basis x delay x exit) at baseline costs size=$%d minliq=$%d gas=$%d, >=50 train trades: %d" % (
            bs, bml, bg, len(rows)))
        L.append("  profitable on BOTH train and test: %d of %d (a high count suggests a real effect, a low one suggests luck)" % (
            pos_both, tot_both))
        L.append("  TOP 15 BY TRAIN PROFIT (then what happened on TEST):")
        for i, (_, c, mt, ms) in enumerate(rows[:15], 1):
            L.append("   %2d. basis=%s delay=%ss exit=[%s]" % (i, c[0], c[1], ex_name(c[2])))
            L.append("       TRAIN %s" % fmt(mt))
            L.append("       TEST  %s" % fmt(ms))
        pr = [r for r in rows if r[3] and r[3]["n"] >= 30]
        pr.sort(key=lambda r: -r[3]["pnl"])
        L.append("  BEST 5 ON TEST ONLY (information only; picking on test is NOT valid evidence):")
        for i, (_, c, mt, ms) in enumerate(pr[:5], 1):
            L.append("   %d. basis=%s delay=%ss exit=[%s] | TEST %s" % (i, c[0], c[1], ex_name(c[2]), fmt(ms)))
        L.append("  COST GRID for the 3 best train signal configs (size x min liquidity x gas), train / test:")
        for _, c, mt, ms in rows[:3]:
            L.append("   signal: basis=%s delay=%ss exit=[%s]" % (c[0], c[1], ex_name(c[2])))
            for size in SIZES:
                for ml in MINLIQ:
                    for gas in GAS:
                        cc = (c[0], c[1], c[2], size, ml, gas)
                        a1, a2 = merge(stats, grp, cc, ("train",)), merge(stats, grp, cc, ("test",))
                        if a1:
                            L.append("     size=$%d minliq=$%d gas=$%d | TRAIN n=%d mean=%+.1f%% PnL=%+.0f$ | TEST n=%d mean=%+.1f%% PnL=%+.0f$" % (
                                size, ml, gas, a1["n"], a1["mean"], a1["pnl"],
                                a2["n"] if a2 else 0, a2["mean"] if a2 else 0.0, a2["pnl"] if a2 else 0.0))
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
                    res.append((m["pnl"], v, m))
            res.sort(key=lambda r: -r[0])
            for _, v, m in res[:8 if name == "exit" else 99]:
                label = ex_name(v) if name == "exit" else str(v)
                L.append("     %-18s %s" % (label, fmt(m)))
        L.append("")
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
    i = bisect.bisect_right(k.cm, ts - 60)
    return k.cums[i], k.cumb[i]


def selftest():
    k = Tok()
    k.tok, k.pool, k.kind, k.quote, k.dq, k.db, k.fid, k.ts0, k.rq = "t", "p", "v3", "WETH", 18, 18, "1", 1000, None
    k.kts, k.kp = [1000], [1.0]
    k.cm, k.ch, k.cl, k.cc = [1020, 1080], [1.2, 1.6], [0.9, 1.1], [1.1, 1.5]
    k.cumb, k.cums = [0, 1, 2], [0, 0, 1]
    tph, slh = scan(k, 1.0, 1020)
    assert tph == [1, None, None], tph
    assert slh == [None, None, None], slh
    assert exit_price(k, 1.0, 1020, ("P", 0.5, 0.2), (tph, slh)) == 1.5
    assert exit_price(k, 1.0, 1020, ("P", 3.0, None), (tph, slh)) == 1.5   # never triggers -> last close
    # V3 round trip without gas: ret = 2*(1-f)^2 - 1
    r, pnl = value(k, 1.0, 2.0, 100, 0, 1.0)
    assert abs(r - (2 * (1 - 0.01) ** 2 - 1)) < 1e-9, r
    # V2 with huge reserves behaves like fee-only
    k.kind, k.rq = "v2", 1e9
    r2, _ = value(k, 1.0, 2.0, 100, 0, 1.0)
    assert abs(r2 - (2 * (1 - 0.003) ** 2 - 1)) < 1e-3, r2
    # total loss: gas is paid on entry only
    r3, p3 = value(k, 1.0, 0.0, 100, 5, 1.0)
    assert abs(p3 + 105) < 1e-9, p3
    assert sells_before(k, 1100) == (0, 1) and sells_before(k, 1200) == (1, 2)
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
    report(stats, trades_by_grp, toks, lags, out)
    print("done in %.0fs" % (time.time() - t0))


if __name__ == "__main__":
    main()
