#!/usr/bin/env python3
"""v4_collect.py v1 (stdlib). Uniswap V4 (Ethereum) pools found by gt_collect: reads Initialize + Swap logs of the
central PoolManager through Etherscan -> price path and REAL quote money (ETH/USDC) that entered the pool by swaps.
data/v4/v4_swaps.txt  I|id|block|ts|token|quote|fee|hooks   S|id|ts|price_in_quote|real_quote_in_pool
reports/v4_report.txt   Secret: ETHERSCAN_API_KEY.  --selftest"""
import os, sys, time
import etherscan_check as ec

MANAGER = "0x000000000004444c5dc75cB358380D2e3dE08A90"
T_INIT = "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
T_SWAP = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"
ZERO = "0x" + "0" * 40
QUOTES = dict(ec.QUOTES); QUOTES[ZERO] = 18
DATA, REPORT, MAX_POOLS = "data/v4/v4_swaps.txt", "reports/v4_report.txt", 60

def logs(topic0, pool, frm, to, pages=5):
    out = []
    for p in range(1, pages + 1):
        d = ec.call(dict(module="logs", action="getLogs", address=MANAGER, topic0=topic0, topic1=pool,
                         topic0_1_opr="and", fromBlock=frm, toBlock=to, page=p, offset=1000))
        res = d.get("result") if isinstance(d, dict) else None
        if not isinstance(res, list):
            break
        out += res
        if len(res) < 1000:
            break
    return out

def decode(init, swaps, dec):
    """init: (cur0, cur1, sqrtP0); swaps: [(ts, amount0, amount1, sqrtP)]; dec: token decimals.
    The quote flow direction is taken from the price move (price up = money came in)."""
    c0, c1, sq = init
    q0 = c0 in QUOTES
    if not q0 and c1 not in QUOTES:
        return None
    qdec = QUOTES[c0 if q0 else c1]
    d0, d1 = (qdec, dec) if q0 else (dec, qdec)
    def price(s):
        raw = (s / 2 ** 96) ** 2 * 10 ** (d0 - d1)          # token1 per token0
        return 1 / raw if q0 else raw
    out, last, money = [], price(sq), 0.0
    for ts, a0, a1, s in swaps:
        p = price(s)
        q = abs(a0 if q0 else a1) / 10 ** qdec
        money += q if p >= last else -q
        out.append((ts, p, money))
        last = p
    return out

def done_ids():
    if not os.path.exists(DATA):
        return set()
    return {ln.split("|")[1].strip() for ln in open(DATA) if ln[:2] in ("I|", "X|")}

def one(pool, created):
    d = ec.call(dict(module="block", action="getblocknobytime", timestamp=created - 120, closest="before"))
    blk = int(d["result"])
    il = logs(T_INIT, pool, blk, blk + 100, pages=1)
    if not il:
        return None
    t, w = il[0]["topics"], ec.words(il[0]["data"])
    c0, c1 = "0x" + t[2][-40:], "0x" + t[3][-40:]
    tok = c1 if c0 in QUOTES else c0
    r = ec.eth_call(tok, "0x313ce567")
    dec = int(r, 16) if r else 18
    b0 = ec.num(il[0]["blockNumber"])
    sw = []
    for lg in logs(T_SWAP, pool, b0, b0 + 7200):
        x = ec.words(lg["data"])
        sw.append((ec.num(lg["timeStamp"]), ec.s256(x[0]), ec.s256(x[1]), int(x[2], 16)))
    res = decode((c0, c1, int(w[3], 16)), sw, dec)
    if res is None:
        return None
    head = "I|%s|%d|%d|%s|%s|%d|0x%s" % (pool, b0, created, tok, c1 if tok == c0 else c0, int(w[0], 16), w[2][-40:])
    return [head] + ["S|%s|%d|%.10g|%.8g" % (pool, ts, p, m) for ts, p, m in res]

def report():
    rows = {}
    for ln in open(DATA):
        c = ln.strip().split("|")
        if c[0] == "I":
            rows[c[1]] = [c[5], []]
        elif c[0] == "S" and c[1] in rows:
            rows[c[1]][1].append((float(c[3]), float(c[4])))
    L = ["V4 REPORT: REAL money in the pool (swap inflow only, LP deposits not counted), first 24h",
         "money in ETH (or stablecoin if quote is a stablecoin); x = last price / first price"]
    for pid, (q, s) in sorted(rows.items(), key=lambda kv: -max([m for _, m in kv[1][1]] + [0])):
        if s:
            L.append("max=%.3f end=%.3f x=%.2f swaps=%d quote=%s pool=%s" % (
                max(m for _, m in s), s[-1][1], s[-1][0] / s[0][0], len(s), "ETH" if q == ZERO else q[:8], pid))
    os.makedirs("reports", exist_ok=True)
    open(REPORT, "w").write("\n".join(L) + "\n")

def main():
    if "--selftest" in sys.argv:
        q = 2 ** 96
        r = decode((ZERO, "0xab", q), [(1, -10 ** 18, 5, q // 2), (2, 10 ** 18, -5, q)], 18)
        assert r[0][1] == 4.0 and r[0][2] == 1.0 and r[1][2] == 0.0, r
        print("selftest OK")
        return
    if not ec.KEY:
        sys.exit("ETHERSCAN_API_KEY is empty")
    os.makedirs("data/v4", exist_ok=True)
    seen, todo = done_ids(), []
    for ln in open("data/gt/pools.txt"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and c[1] == "eth" and c[9].startswith("uniswap-v4") and c[2] not in seen:
            if time.time() - int(c[4]) > 25 * 3600 and float(c[6]) >= 8000:
                todo.append((c[2], int(c[4])))
    ok = bad = 0
    with open(DATA, "a") as fh:
        for pool, created in todo[:MAX_POOLS]:
            try:
                lines = one(pool, created)
            except Exception as e:
                print("error", pool[:12], type(e).__name__)
                bad += 1
                continue
            fh.write("\n".join(lines or ["X|" + pool]) + "\n")
            ok += bool(lines)
    report()
    print("v4 pools due=%d ok=%d errors=%d calls=%d" % (len(todo), ok, bad, ec.CALLS[0]))

if __name__ == "__main__":
    main()
