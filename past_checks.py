#!/usr/bin/env python3
"""past_checks.py v1 (stdlib). Two checks on the 2024 sample (fresh ATH alerts, liquidity >= 10k) -> reports/past_checks.txt
  bots  : sandwich-bot frequency in the first hour of each V2 pool, from Etherscan Swap logs (secret ETHERSCAN_API_KEY)
  honey : honeypot.is simulation TODAY for every token of the sample (keyless). Limits: dead pools give 'no data'.
  python3 past_checks.py bots | honey | live | report | --selftest
Raw results: data/safety/bots_2024.txt  data/safety/honeypot_2024.txt  (resumable, one line per pool/token)"""
import json, os, sys, time, urllib.request
from collections import defaultdict

D = "data/safety"
SWAP2 = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
SWAP3 = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"   # Uniswap V3 Swap
BOT_FILE, HP_FILE, REPORT = D + "/bots_2024b.txt", D + "/honeypot_2024.txt", "reports/past_checks.txt"
LIVE_FILE = D + "/bots_liveb.txt"


def sample():
    import backtest as bt
    toks, posts = bt.load_chain(), bt.load_posts()
    out = []
    for tok, k in toks.items():
        row = posts.get(k.fid)
        lq = bt.liq_usd(k)
        if row and row[1] == "ATH" and row[2] < 3600 and lq and lq >= 10000:
            out.append((tok, k.pool, k.ts0, k.kind, k.quote, lq))
    return out


def done(path):
    return {ln.split("|")[0] for ln in open(path, encoding="utf-8")} if os.path.exists(path) else set()


ROUTERS = {a.lower() for a in (
    "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D", "0xf164fC0Ec4E93095b804a4795bBe1e041497b92a",   # Uniswap V2 routers
    "0xE592427A0AEce92De3Edee1F18E0157C05861564", "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",   # V3 routers
    "0xEf1c6E67703c7BD7107eed8303Fbe6EC2554BF6B", "0x3fC91A3afd70395Cd496C647d5a6CC9D4B2b7FAD",   # Universal routers
    "0x66a9893cC07D91D95644AEDD05D03f95e1dBA8Af", "0x1111111254EEB25477B68fb85Ed929f73A960582",   # V4 universal, 1inch v5
    "0x111111125421cA6dc452d289314280a0f8842A65", "0xDef1C0ded9bec7F1a1670819833240f027b25EfF",   # 1inch v6, 0x
    "0xd9e1cE17f2641f24aE83637ab66a2cca9C378B9F")}                                                # Sushi


def _find(swaps, linked):
    byb = defaultdict(list)
    for s in swaps:
        byb[s[0]].append(s)
    victims, profit, used = 0, 0.0, set()
    for blk, lst in byb.items():
        lst.sort(key=lambda s: s[1])
        for i, a in enumerate(lst):
            if not a[5] or a[2] in used:
                continue
            for k in range(i + 2, len(lst)):
                b = lst[k]
                if b[5] or b[2] == a[2] or not linked(a, b):
                    continue
                mid = [m for m in lst[i + 1:k] if m[5] and m[2] not in (a[2], b[2]) and m[3] != a[3]]
                if mid:
                    victims += len(mid)
                    profit += b[6] - a[6]
                    used.update((a[2], b[2]))
                    break
    return victims, profit


def detect(swaps):
    """swaps = [(block, logidx, tx, sender, to, is_buy, quote_amount)] of ONE pool.
    Sandwich = same block: buy i < victim buy j < sell k (different txs). Two definitions:
      LOOSE  : i and k share sender/recipient (shared routers cause FALSE positives -> upper bound)
      STRICT : i and k share a sender that is NOT a known router (bots calling the pool/PoolManager directly -> lower bound)
    Returns (victims_loose, profit_loose, victims_strict, profit_strict)."""
    loose = lambda a, b: a[3] == b[3] or a[4] == b[3] or a[4] == b[4]
    strict = lambda a, b: a[3] == b[3] and a[3] not in ROUTERS
    return _find(swaps, loose) + _find(swaps, strict)


def parse_swaps(logs, token0_is_quote):
    out = []
    for lg in logs:
        t = lg["topics"]
        w = [int(lg["data"][2 + 64 * i:2 + 64 * (i + 1)], 16) for i in range(4)]
        in0, in1, out0, out1 = w
        buy = (in0 > 0) if token0_is_quote else (in1 > 0)
        q = ((in0 if buy else out0) if token0_is_quote else (in1 if buy else out1)) / 1e18
        out.append((int(lg["blockNumber"], 16), int(lg["logIndex"], 16) if lg["logIndex"] != "0x" else 0,
                    lg["transactionHash"], "0x" + t[1][-40:], "0x" + t[2][-40:], buy, q))
    return out


def s256(h):
    v = int(h, 16)
    return v - (1 << 256) if v >> 255 else v


def parse_swaps_v3(logs, token0_is_quote):
    """V3 Swap data: amount0, amount1 (signed, + = into the pool), sqrtPrice, liquidity, tick."""
    out = []
    for lg in logs:
        t = lg["topics"]
        a0, a1 = s256(lg["data"][2:66]), s256(lg["data"][66:130])
        qa = a0 if token0_is_quote else a1
        out.append((int(lg["blockNumber"], 16), int(lg["logIndex"], 16) if lg["logIndex"] != "0x" else 0,
                    lg["transactionHash"], "0x" + t[1][-40:], "0x" + t[2][-40:], qa > 0, abs(qa) / 1e18))
    return out


def swaps_v4(pool, created_ts):
    """Uniswap V4 pool (PoolManager logs). Buy/sell is taken from the direction of the price move."""
    import etherscan_check as ec
    import v4_collect as v4
    blk = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=created_ts - 120, closest="before"))["result"])
    il = v4.logs(v4.T_INIT, pool, blk, blk + 100, pages=1)
    if not il:
        return None
    t, w = il[0]["topics"], ec.words(il[0]["data"])
    c0 = "0x" + t[2][-40:]
    q0 = c0 in v4.QUOTES
    last, b0, out = int(w[3], 16), ec.num(il[0]["blockNumber"]), []
    for lg in v4.logs(v4.T_SWAP, pool, b0, b0 + 300):
        x = ec.words(lg["data"])
        sq = int(x[2], 16)
        buy = (sq < last) if q0 else (sq > last)            # token price in quote rises when the pool price moves toward the quote
        last = sq
        qa = abs(ec.s256(x[0] if q0 else x[1])) / 1e18
        out.append((ec.num(lg["blockNumber"]), ec.num(lg["logIndex"] or "0x0"), lg["transactionHash"],
                    "0x" + lg["topics"][2][-40:], "tx:" + lg["transactionHash"], buy, qa))
    return out


def bots():
    import etherscan_check as ec
    os.makedirs(D, exist_ok=True)
    have = done(BOT_FILE)
    with open(BOT_FILE, "a", encoding="utf-8") as fh:
        for tok, pool, ts0, kind, quote, lq in sample():
            if pool in have:
                continue
            try:
                if kind.lower() not in ("v2", "v3"):
                    fh.write("%s|skip_%s\n" % (pool, kind)); continue
                d = ec.call(dict(module="block", action="getblocknobytime", timestamp=ts0 - 30, closest="before"))
                b0 = int(d["result"])
                v3 = kind.lower() == "v3"
                lg = ec.get_logs(pool, SWAP3 if v3 else SWAP2, b0, b0 + 300, max_pages=3)
                t0 = ec.eth_call(pool, "0x0dfe1681")
                if not t0:
                    fh.write("%s|no_token0\n" % pool); continue
                q0 = ("0x" + t0[-40:]).lower() in {a.lower() for a in ec.QUOTES}
                sw = (parse_swaps_v3 if v3 else parse_swaps)(lg, q0)
                vl, pl, vs, ps = detect(sw)
                buys = sum(1 for s in sw if s[5])
                fh.write("%s|ok|%d|%d|%d|%.4f|%d|%.4f\n" % (pool, len(sw), buys, vl, pl, vs, ps))
            except Exception as e:
                fh.write("%s|error_%s\n" % (pool, type(e).__name__))
            fh.flush()


def live(limit=40):
    """Forward measurement: Ethereum V2 pools found by gt_collect, first hour of swaps (needs ETHERSCAN_API_KEY)."""
    import etherscan_check as ec
    os.makedirs(D, exist_ok=True)
    have, now, todo, v3set, v4set = done(LIVE_FILE), time.time(), [], set(), set()
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and c[1] == "eth" and any(x in c[9].lower() for x in ("v2", "v3", "v4")) and c[2] not in have and len(c) > 6:
            cts = int(c[4] or 0)
            if cts and 2 * 3600 < now - cts < 30 * 3600 and float(c[6]) >= 8000:
                todo.append((c[2], cts))
                if "v3" in c[9].lower():
                    v3set.add(c[2])
                if "v4" in c[9].lower():
                    v4set.add(c[2])
    with open(LIVE_FILE, "a", encoding="utf-8") as fh:
        for pool, cts in todo[:limit]:
            try:
                if pool in v4set:
                    sw = swaps_v4(pool, cts)
                    if sw is None:
                        fh.write("%s|no_init\n" % pool); continue
                else:
                    b0 = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=cts - 30, closest="before"))["result"])
                    v3 = pool in v3set
                    lg = ec.get_logs(pool, SWAP3 if v3 else SWAP2, b0, b0 + 300, max_pages=3)
                    t0 = ec.eth_call(pool, "0x0dfe1681")
                    if not t0:
                        fh.write("%s|no_token0\n" % pool); continue
                    q0 = ("0x" + t0[-40:]).lower() in {a.lower() for a in ec.QUOTES}
                    sw = (parse_swaps_v3 if v3 else parse_swaps)(lg, q0)
                vl, pl, vs, ps = detect(sw)
                fh.write("%s|ok|%d|%d|%d|%.4f|%d|%.4f\n" % (pool, len(sw), sum(1 for s in sw if s[5]), vl, pl, vs, ps))
            except Exception as e:
                fh.write("%s|error_%s\n" % (pool, type(e).__name__))
            fh.flush()


def honey():
    os.makedirs(D, exist_ok=True)
    have = done(HP_FILE)
    with open(HP_FILE, "a", encoding="utf-8") as fh:
        for tok, *_ in sample():
            if tok in have:
                continue
            try:
                url = "https://api.honeypot.is/v2/IsHoneypot?address=%s&chainID=1" % tok
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=40) as r:
                    j = json.loads(r.read().decode())
                hp = j.get("honeypotResult") or {}
                sim = j.get("simulationResult") or {}
                fh.write("%s|ok|%s|%s|%s|%s|%s\n" % (tok, hp.get("isHoneypot"), sim.get("buyTax", ""), sim.get("sellTax", ""),
                                                     str(hp.get("honeypotReason", "")).replace("|", "/")[:60], j.get("simulationSuccess")))
            except Exception as e:
                fh.write("%s|error_%s\n" % (tok, type(e).__name__))
            fh.flush()
            time.sleep(2)


def report():
    L = ["PAST CHECKS on the 2024 sample (fresh ATH alerts of the OLD channel, Ethereum, liquidity >= 10k)",
         "TRAPS: bots can sandwich buys; honeypots allow buying but not selling; 'no data' tokens are mostly dead pools."]
    if os.path.exists(BOT_FILE):
        ok = [ln.strip().split("|") for ln in open(BOT_FILE) if "|ok|" in ln and len(ln.strip().split("|")) >= 8]
        n = len(ok)
        if n:
            bu = sum(int(c[3]) for c in ok)
            vl, vs = sum(int(c[4]) for c in ok), sum(int(c[6]) for c in ok)
            L += ["", "=== SANDWICH BOTS (V2/V3 pools, first ~1 hour, 2024 sample) ===",
                  "pools checked=%d; pools with a sandwich: loose=%d strict=%d" % (n, sum(1 for c in ok if int(c[4]) > 0), sum(1 for c in ok if int(c[6]) > 0)),
                  "buys=%d; buys inside a sandwich: STRICT (direct bots, lower bound)=%.1f%%  LOOSE (upper bound, includes shared-router false positives)=%.1f%%" % (
                      bu, 100 * vs / max(1, bu), 100 * vl / max(1, bu)),
                  "bot profit: strict=%.2f ETH, loose=%.2f ETH (loose is inflated)" % (sum(float(c[7]) for c in ok), sum(float(c[5]) for c in ok)),
                  "Reality is between the two. For a $100 entry assume the STRICT share of fills is worse; STRESS fills in the exits report are the cost proxy."]
        L.append("skipped/errors: %d" % (sum(1 for _ in open(BOT_FILE)) - n))
    if os.path.exists(LIVE_FILE):
        ok = [ln.strip().split("|") for ln in open(LIVE_FILE) if "|ok|" in ln and len(ln.strip().split("|")) >= 8]
        if ok:
            bu = sum(int(c[3]) for c in ok)
            L += ["", "=== SANDWICH BOTS, LIVE (our own discovered Ethereum V2/V3/V4 pools, first hour) ===",
                  "pools=%d; pools with a sandwich: loose=%d strict=%d; buys=%d; buys inside a sandwich: strict=%.1f%% loose=%.1f%%" % (
                      len(ok), sum(1 for c in ok if int(c[4]) > 0), sum(1 for c in ok if int(c[6]) > 0), bu,
                      100 * sum(int(c[6]) for c in ok) / max(1, bu), 100 * sum(int(c[4]) for c in ok) / max(1, bu))]
    SIM = D + "/sellsim_2024.txt"
    if os.path.exists(SIM):
        rows = [ln.strip().split("|") for ln in open(SIM) if ln.strip()]
        ok = [c for c in rows if len(c) >= 5]
        if ok:
            f = lambda c, i: c[i] if len(c) > i else ""
            hp_in = sum(1 for c in ok if c[1] == "2")
            hp_perm = sum(1 for c in ok if c[1] == "2" and c[3] == "2")
            hp_temp = sum(1 for c in ok if c[1] == "2" and c[3] == "0")
            hp_out = sum(1 for c in ok if c[1] == "0" and c[3] == "2")
            tax_in = sum(1 for c in ok if c[1] == "0" and c[2] and float(c[2]) >= 30)
            tax_gone = sum(1 for c in ok if c[1] == "0" and c[2] and float(c[2]) >= 30 and c[3] == "0" and c[4] and float(c[4]) < 30)
            noroute = sum(1 for c in ok if c[1] == "1")
            L += ["", "=== OWN SELL SIMULATION (V2 tokens, eth_call at the block of entry +5 min and of exit +4 h) ===",
                  "tokens=%d | sell REVERTED at entry=%d (still blocked at exit=%d = real honeypot; sellable again at exit=%d = launch restriction or same-block rule, NOT a permanent trap)" % (
                      len(ok), hp_in, hp_perm, hp_temp),
                  "round-trip loss >=30%% at entry=%d (loss gone by exit=%d: launch tax that decays) | sellable at entry but BLOCKED at exit=%d | no V2 route (inconclusive)=%d" % (
                      tax_in, tax_gone, hp_out, noroute),
                  "NOTE: the test buys and sells inside ONE call, so tokens that forbid selling in the same block also show as reverted.",
                  "meaning: an entry the bot cannot sell back is a total loss that a price-only backtest hides."]
    V4F = D + "/sellsim_v4.txt"
    if os.path.exists(V4F):
        rows = [ln.strip().split("|") for ln in open(V4F) if ln.strip()]
        ok = [c for c in rows if len(c) >= 6 and not c[2].startswith("error")]
        if ok:
            cnt = lambda f: sum(1 for c in ok if f(c))
            L += ["", "=== OWN SELL SIMULATION - UNISWAP V4 (pools found by our collector, native-ETH quote; test at entry +5 min and exit +4 h) ===",
                  "pools=%d (with a hook=%d) | sell REVERTED at entry=%d (still at exit=%d) | loss>=30%% at entry=%d | reverted/inconclusive (status 4)=%d | unsupported quote=%d" % (
                      len(ok), cnt(lambda c: c[1] == "hook"), cnt(lambda c: c[2] == "2"), cnt(lambda c: c[2] == "2" and c[4] == "2"),
                      cnt(lambda c: c[2] == "0" and c[3] and float(c[3]) >= 30), cnt(lambda c: c[2] == "4"), cnt(lambda c: c[2] == "5"))]
    if os.path.exists(HP_FILE):
        rows = [ln.strip().split("|") for ln in open(HP_FILE)]
        ok = [c for c in rows if len(c) > 5 and c[1] == "ok"]
        hp = [c for c in ok if c[2] == "True" and "liquidity" not in c[5].lower()]
        tax = [c for c in ok if c not in hp and c[4] not in ("", "None") and float(c[4]) >= 30]
        sim_ok = sum(1 for c in ok if len(c) > 6 and c[6] == "True")
        L += ["", "=== HONEYPOT SIMULATION TODAY (honeypot.is) - a zero here does NOT mean safe: dead pools cannot be simulated ===",
              "simulation actually succeeded for %d of %d answers (rows from the older version have no such field)" % (sim_ok, len(ok)),
              "tokens=%d, answered=%d, honeypot=%d, sell tax >=30%%=%d, no data or error=%d" % (
                  len(rows), len(ok), len(hp), len(tax), len(rows) - len(ok))]
    os.makedirs("reports", exist_ok=True)
    open(REPORT, "w", encoding="utf-8").write("\n".join(L) + "\n")
    print("\n".join(L))


def selftest():
    S = lambda blk, idx, tx, snd, to, buy, q: (blk, idx, tx, snd, to, buy, q)
    sw = [S(1, 1, "a", "0xbot", "0xbot", True, 1.0), S(1, 2, "v", "0xrouter", "0xvic", True, 0.5),
          S(1, 3, "b", "0xbot", "0xbot", False, 1.2), S(2, 1, "c", "0xr", "0xu", True, 0.3)]
    d = detect(sw)
    assert d[0] == 1 and d[2] == 1 and abs(d[1] - 0.2) < 1e-9 and abs(d[3] - 0.2) < 1e-9, d
    R = "0x7a250d5630b4cf539739df2c5dacb4c659f2488d"           # shared router: loose yes, strict NO
    sw2 = [S(1, 1, "a", R, "0x1", True, 1.0), S(1, 2, "v", "0xother", "0x2", True, 0.5), S(1, 3, "b", R, "0x3", False, 1.2)]
    d2 = detect(sw2)
    assert d2[0] == 1 and d2[2] == 0, d2
    assert detect(sw[:1] + sw[3:]) == (0, 0.0, 0, 0.0)
    lg = [{"topics": ["", "0x" + "0" * 24 + "ab" * 20, "0x" + "0" * 24 + "cd" * 20], "blockNumber": "0x5", "logIndex": "0x2",
           "transactionHash": "0xh", "data": "0x" + "%064x" % (10 ** 18) + "0" * 64 + "0" * 64 + "%064x" % 5}]
    p = parse_swaps(lg, True)[0]
    assert p[5] is True and abs(p[6] - 1.0) < 1e-9 and p[0] == 5
    w = lambda x: "%064x" % (x % (1 << 256))
    lg3 = [{"topics": ["", "0x" + "0" * 24 + "ab" * 20, "0x" + "0" * 24 + "cd" * 20], "blockNumber": "0x5", "logIndex": "0x1",
            "transactionHash": "0xh", "data": "0x" + w(10 ** 18) + w(-5 * 10 ** 20) + "0" * 192}]
    q = parse_swaps_v3(lg3, True)[0]
    assert q[5] is True and abs(q[6] - 1.0) < 1e-9
    q = parse_swaps_v3(lg3, False)[0]
    assert q[5] is False
    print("selftest OK")


if __name__ == "__main__":
    a = sys.argv[1] if len(sys.argv) > 1 else ""
    {"bots": bots, "honey": honey, "live": live, "report": report}.get(a, selftest if a == "--selftest" else report)()
    if a in ("bots", "honey", "live"):
        report()
