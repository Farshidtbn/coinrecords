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
BOT_FILE, HP_FILE, REPORT = D + "/bots_2024.txt", D + "/honeypot_2024.txt", "reports/past_checks.txt"
LIVE_FILE = D + "/bots_live.txt"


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


def detect(swaps):
    """swaps = [(block, logidx, tx, sender, to, is_buy, quote_amount)] of ONE pool.
    Sandwich: same block, buy i < victim buy j < sell k, i and k from different txs, linked by sender/recipient,
    and j is a different tx. Returns (victims, bot_profit_quote)."""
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
                if b[5] or b[2] == a[2] or not (a[3] == b[3] or a[4] == b[3] or a[4] == b[4]):
                    continue
                mid = [m for m in lst[i + 1:k] if m[5] and m[2] not in (a[2], b[2]) and m[3] != a[3]]
                if mid:
                    victims += len(mid)
                    profit += b[6] - a[6]
                    used.update((a[2], b[2]))
                    break
    return victims, profit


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


def bots():
    import etherscan_check as ec
    os.makedirs(D, exist_ok=True)
    have = done(BOT_FILE)
    with open(BOT_FILE, "a", encoding="utf-8") as fh:
        for tok, pool, ts0, kind, quote, lq in sample():
            if pool in have:
                continue
            try:
                if kind.lower() != "v2":
                    fh.write("%s|skip_%s\n" % (pool, kind)); continue
                d = ec.call(dict(module="block", action="getblocknobytime", timestamp=ts0 - 30, closest="before"))
                b0 = int(d["result"])
                lg = ec.get_logs(pool, SWAP2, b0, b0 + 300, max_pages=3)
                t0 = ec.eth_call(pool, "0x0dfe1681")
                if not t0:
                    fh.write("%s|no_token0\n" % pool); continue
                q0 = ("0x" + t0[-40:]).lower() in {a.lower() for a in ec.QUOTES}
                sw = parse_swaps(lg, q0)
                v, pr = detect(sw)
                buys = sum(1 for s in sw if s[5])
                fh.write("%s|ok|%d|%d|%d|%.4f\n" % (pool, len(sw), buys, v, pr))
            except Exception as e:
                fh.write("%s|error_%s\n" % (pool, type(e).__name__))
            fh.flush()


def live(limit=40):
    """Forward measurement: Ethereum V2 pools found by gt_collect, first hour of swaps (needs ETHERSCAN_API_KEY)."""
    import etherscan_check as ec
    os.makedirs(D, exist_ok=True)
    have, now, todo = done(LIVE_FILE), time.time(), []
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and c[1] == "eth" and "v2" in c[9].lower() and c[2] not in have and len(c) > 6:
            cts = int(c[4] or 0)
            if cts and 2 * 3600 < now - cts < 30 * 3600 and float(c[6]) >= 8000:
                todo.append((c[2], cts))
    with open(LIVE_FILE, "a", encoding="utf-8") as fh:
        for pool, cts in todo[:limit]:
            try:
                b0 = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=cts - 30, closest="before"))["result"])
                lg = ec.get_logs(pool, SWAP2, b0, b0 + 300, max_pages=3)
                t0 = ec.eth_call(pool, "0x0dfe1681")
                if not t0:
                    fh.write("%s|no_token0\n" % pool); continue
                q0 = ("0x" + t0[-40:]).lower() in {a.lower() for a in ec.QUOTES}
                sw = parse_swaps(lg, q0)
                v, pr = detect(sw)
                fh.write("%s|ok|%d|%d|%d|%.4f\n" % (pool, len(sw), sum(1 for s in sw if s[5]), v, pr))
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
                fh.write("%s|ok|%s|%s|%s|%s\n" % (tok, hp.get("isHoneypot"), sim.get("buyTax", ""), sim.get("sellTax", ""),
                                                  str(hp.get("honeypotReason", "")).replace("|", "/")[:60]))
            except Exception as e:
                fh.write("%s|error_%s\n" % (tok, type(e).__name__))
            fh.flush()
            time.sleep(2)


def report():
    L = ["PAST CHECKS on the 2024 sample (fresh ATH alerts of the OLD channel, Ethereum, liquidity >= 10k)",
         "TRAPS: bots can sandwich buys; honeypots allow buying but not selling; 'no data' tokens are mostly dead pools."]
    if os.path.exists(BOT_FILE):
        ok = [ln.strip().split("|") for ln in open(BOT_FILE) if "|ok|" in ln]
        n = len(ok)
        if n:
            bu = sum(int(c[3]) for c in ok)
            vic = sum(int(c[4]) for c in ok)
            pr = sum(float(c[5]) for c in ok)
            hit = sum(1 for c in ok if int(c[4]) > 0)
            L += ["", "=== SANDWICH BOTS (V2 pools, swaps in the first ~1 hour) ===",
                  "pools checked=%d, pools with >=1 sandwich=%d (%.0f%%)" % (n, hit, 100 * hit / n),
                  "buys=%d, buys inside a sandwich=%d (%.1f%%), bot profit total=%.2f ETH" % (bu, vic, 100 * vic / max(1, bu), pr),
                  "Use: for a $100 entry assume this share of fills is worse; STRESS fills in the exits report are the cost proxy."]
        L.append("skipped/errors: %d" % (sum(1 for _ in open(BOT_FILE)) - n))
    if os.path.exists(LIVE_FILE):
        ok = [ln.strip().split("|") for ln in open(LIVE_FILE) if "|ok|" in ln]
        if ok:
            bu = sum(int(c[3]) for c in ok); vic = sum(int(c[4]) for c in ok)
            L += ["", "=== SANDWICH BOTS, LIVE (our own discovered Ethereum V2 pools, first hour) ===",
                  "pools=%d, pools with >=1 sandwich=%d (%.0f%%), buys=%d, buys inside a sandwich=%d (%.1f%%), bot profit=%.2f ETH" % (
                      len(ok), sum(1 for c in ok if int(c[4]) > 0), 100 * sum(1 for c in ok if int(c[4]) > 0) / len(ok),
                      bu, vic, 100 * vic / max(1, bu), sum(float(c[5]) for c in ok))]
    if os.path.exists(HP_FILE):
        rows = [ln.strip().split("|") for ln in open(HP_FILE)]
        ok = [c for c in rows if len(c) > 5 and c[1] == "ok"]
        hp = [c for c in ok if c[2] == "True" and "liquidity" not in c[5].lower()]
        tax = [c for c in ok if c not in hp and c[4] not in ("", "None") and float(c[4]) >= 30]
        L += ["", "=== HONEYPOT SIMULATION TODAY (honeypot.is) ===",
              "tokens=%d, answered=%d, honeypot=%d, sell tax >=30%%=%d, no data or error=%d" % (
                  len(rows), len(ok), len(hp), len(tax), len(rows) - len(ok))]
    os.makedirs("reports", exist_ok=True)
    open(REPORT, "w", encoding="utf-8").write("\n".join(L) + "\n")
    print("\n".join(L))


def selftest():
    S = lambda blk, idx, tx, snd, to, buy, q: (blk, idx, tx, snd, to, buy, q)
    sw = [S(1, 1, "a", "0xbot", "0xbot", True, 1.0), S(1, 2, "v", "0xrouter", "0xvic", True, 0.5),
          S(1, 3, "b", "0xbot", "0xbot", False, 1.2), S(2, 1, "c", "0xr", "0xu", True, 0.3)]
    assert detect(sw) == (1, 0.2) or abs(detect(sw)[1] - 0.2) < 1e-9, detect(sw)
    assert detect(sw[:1] + sw[3:]) == (0, 0.0)
    lg = [{"topics": ["", "0x" + "0" * 24 + "ab" * 20, "0x" + "0" * 24 + "cd" * 20], "blockNumber": "0x5", "logIndex": "0x2",
           "transactionHash": "0xh", "data": "0x" + "%064x" % (10 ** 18) + "0" * 64 + "0" * 64 + "%064x" % 5}]
    p = parse_swaps(lg, True)[0]
    assert p[5] is True and abs(p[6] - 1.0) < 1e-9 and p[0] == 5
    print("selftest OK")


if __name__ == "__main__":
    a = sys.argv[1] if len(sys.argv) > 1 else ""
    {"bots": bots, "honey": honey, "live": live, "report": report}.get(a, selftest if a == "--selftest" else report)()
    if a in ("bots", "honey", "live"):
        report()
