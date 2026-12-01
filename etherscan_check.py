#!/usr/bin/env python3
"""
etherscan_check.py  v3.1  (stdlib only)
Validation test of the CoinRecords alerts using real on-chain Swap logs from the
Etherscan V2 API (free key, Ethereum mainnet, chainid=1).

For a small sample of pairs from data/coinrecords_posts.txt it:
  1. finds the block of the alert transaction (tx_new),
  2. downloads the Swap logs of that pair around the alert (1h before, 4h after),
  3. rebuilds the price series and compares it with the price printed in the post,
  4. measures what a delayed entry (12s, 60s, 5min, 1h) would have returned,
  5. writes a plain text report and prints how many API calls were used.

Run (GitHub Actions, secret ETHERSCAN_API_KEY):
  python3 etherscan_check.py --n 10 --out reports/etherscan_validation.txt
Self test of the math (no network):
  python3 etherscan_check.py --selftest
"""
import json
import os
import random
import sys
import time
import urllib.parse
import urllib.request

API = "https://api.etherscan.io/v2/api"
KEY = os.environ.get("ETHERSCAN_API_KEY", "")
DATA = "data/coinrecords_posts.txt"
SLEEP = 0.4            # about 2.5 calls/s (free limit is 3/s)
CALLS = [0]
LAST = [None]   # last raw API reply (for diagnosis; never contains the key)

WETH = "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
DAI = "0x6b175474e89094c44da98b954eedeac495271d0f"
QUOTES = {WETH: 18, USDC: 6, USDT: 6, DAI: 18}
ETH_USDC_PAIR = "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc"   # Uniswap V2 USDC/WETH
T_V2_SWAP = "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822"
T_V2_SYNC = "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1"
T_V3_SWAP = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
T_TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


class DailyLimit(Exception):
    """Raised when Etherscan says the daily request cap is used up."""


def num(s):
    s = str(s)
    return int(s, 16) if s.startswith("0x") else int(s)


def call(params, tries=6):
    q = dict(params)
    q["chainid"] = 1
    q["apikey"] = KEY
    url = API + "?" + urllib.parse.urlencode(q)
    for i in range(tries):
        time.sleep(SLEEP)
        CALLS[0] += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                d = json.loads(r.read().decode())
        except Exception:
            time.sleep(2 * (i + 1))
            continue
        LAST[0] = d
        msg = str(d.get("result", "")) if isinstance(d, dict) else ""
        low = msg.lower()
        if "daily" in low or "per day" in low:
            raise DailyLimit(msg)
        if "rate limit" in low or "limit reached" in low:
            time.sleep(2 * (i + 1))
            continue
        return d
    return None


def last_reply():
    return json.dumps(LAST[0], ensure_ascii=False)[:250] if LAST[0] is not None else "no reply"


def ping():
    """Cheap health check: current block number. Returns (ok, text)."""
    d = call(dict(module="proxy", action="eth_blockNumber"))
    r = d.get("result") if isinstance(d, dict) else None
    ok = isinstance(r, str) and r.startswith("0x")
    return ok, (("block=%d" % num(r)) if ok else "reply=" + last_reply())


def rpc(action, **kw):
    d = call(dict(module="proxy", action=action, **kw))
    return d.get("result") if isinstance(d, dict) else None


def eth_call(to, data):
    r = rpc("eth_call", to=to, data=data, tag="latest")
    return r if isinstance(r, str) and r.startswith("0x") and len(r) > 2 else None


def get_logs(addr, topic0, frm, to, max_pages=6):
    out = []
    for p in range(1, max_pages + 1):
        d = call(dict(module="logs", action="getLogs", address=addr, topic0=topic0,
                      fromBlock=frm, toBlock=to, page=p, offset=1000))
        res = d.get("result") if isinstance(d, dict) else None
        if not isinstance(res, list) or not res:
            break
        out += res
        if len(res) < 1000:
            break
    return out


def words(data):
    h = data[2:]
    return [h[i:i + 64] for i in range(0, len(h), 64)]


def s256(x):
    v = int(x, 16)
    return v - (1 << 256) if v >= (1 << 255) else v


def swap_price(lg, info):
    """Return (price of base token in quote token, 'buy'|'sell') or None."""
    w = words(lg["data"])
    q_idx, dq, db = info["q_idx"], info["dq"], info["db"]
    if info["kind"] == "v2":
        if len(w) < 4:
            return None
        a0i, a1i, a0o, a1o = (int(x, 16) for x in w[:4])
        qi, qo = (a0i, a0o) if q_idx == 0 else (a1i, a1o)
        bi, bo = (a1i, a1o) if q_idx == 0 else (a0i, a0o)
        qa, ba = qi + qo, bi + bo
        if qa == 0 or ba == 0:
            return None
        return (qa / 10 ** dq) / (ba / 10 ** db), ("buy" if qi > 0 else "sell")
    if len(w) < 3:
        return None
    a0, a1, sp = s256(w[0]), s256(w[1]), int(w[2], 16)
    raw = (sp / 2 ** 96) ** 2                      # token1 per token0, raw units
    p10 = raw * 10 ** (info["d0"] - info["d1"])    # token1 per token0, human units
    if q_idx == 1:
        price, qamt = p10, a1
    else:
        price, qamt = (1 / p10 if p10 else None), a0
    if not price:
        return None
    return price, ("buy" if qamt > 0 else "sell")


def pair_info(pair):
    t0 = eth_call(pair, "0x0dfe1681")
    t1 = eth_call(pair, "0xd21220a7")
    if not t0 or not t1:
        return None
    a0, a1 = "0x" + t0[-40:], "0x" + t1[-40:]
    if eth_call(pair, "0x0902f1ac"):
        kind = "v2"
    elif eth_call(pair, "0x3850c7bd"):
        kind = "v3"
    else:
        return None
    if a0 in QUOTES:
        q_idx, quote, base = 0, a0, a1
    elif a1 in QUOTES:
        q_idx, quote, base = 1, a1, a0
    else:
        return {"unsupported": "quote token is not WETH/USDC/USDT/DAI", "kind": kind}
    d = eth_call(base, "0x313ce567")
    db = num(d) if d else 18
    s = eth_call(base, "0x18160ddd")
    supply = num(s) if s else 0
    dq = QUOTES[quote]
    d0, d1 = (dq, db) if q_idx == 0 else (db, dq)
    return {"kind": kind, "q_idx": q_idx, "quote": quote, "base": base,
            "dq": dq, "db": db, "d0": d0, "d1": d1, "supply": supply}


def eth_usd(blk):
    logs = get_logs(ETH_USDC_PAIR, T_V2_SYNC, blk - 8, blk + 8, max_pages=1)
    best = None
    for lg in logs:
        w = words(lg["data"])
        r0, r1 = int(w[0], 16), int(w[1], 16)
        if r1 == 0:
            continue
        cand = (abs(num(lg["blockNumber"]) - blk), (r0 / 1e6) / (r1 / 1e18))
        if best is None or cand[0] < best[0]:
            best = cand
    return best[1] if best else None


def find_pool(token, receipt):
    """The address in the DexScreener link is usually the TOKEN, not the pool.
    In the alert transaction, the pool is the contract that emitted a Swap event and
    exchanged this token (a Transfer of the token from/to that contract)."""
    logs = receipt.get("logs", []) if isinstance(receipt, dict) else []
    token = token.lower()
    pools = [lg["address"].lower() for lg in logs
             if lg.get("topics") and lg["topics"][0].lower() in (T_V2_SWAP, T_V3_SWAP)]
    for lg in logs:
        t = [x.lower() for x in lg.get("topics", [])]
        if lg["address"].lower() == token and len(t) >= 3 and t[0] == T_TRANSFER:
            for p in pools:
                pad = "0x" + "0" * 24 + p[2:]
                if t[1] == pad or t[2] == pad:
                    return p
    return None


def load_rows():
    rows = []
    with open(DATA, encoding="utf-8") as f:
        for ln in f:
            if ln.startswith("#"):
                continue
            c = ln.rstrip("\n").split("|")
            if len(c) >= 16 and c[2] in ("ATH", "ATL") and c[13].startswith("0x"):
                rows.append(c)
    return rows


def pick(n):
    rows = load_rows()
    rnd = random.Random(7)
    fresh = [r for r in rows if r[2] == "ATH" and int(r[11]) < 3600]
    old = [r for r in rows if r[2] == "ATL" and int(r[11]) >= 7 * 86400 and float(r[12]) >= 1000]
    rnd.shuffle(fresh)
    rnd.shuffle(old)
    out, seen = [], set()
    for src, k in ((fresh, (n + 1) // 2), (old, n // 2)):
        c = 0
        for r in src:
            if r[4] not in seen and c < k:
                seen.add(r[4])
                out.append(r)
                c += 1
    return out


def pct(a, b):
    return "n/a" if not a or not b else "%+.1f%%" % ((b / a - 1) * 100)


def check(r, lines):
    addr, tx_new = r[4], r[13]
    c0 = CALLS[0]
    lines.append("id=%s kind=%s name=%s link_address=%s time=%s" % (r[0], r[2], r[5], addr, r[1]))
    rc = rpc("eth_getTransactionReceipt", txhash=tx_new)
    if not isinstance(rc, dict) or not rc.get("blockNumber"):
        lines.append("  SKIP: alert transaction receipt not found | last API reply: %s" % last_reply())
        return
    blk = num(rc["blockNumber"])
    pool = find_pool(addr, rc)
    how = "token_link->pool_from_tx"
    if pool is None:
        pool, how = addr, "link_address_used_as_pool"
    info = pair_info(pool)
    if info is None:
        lines.append("  SKIP: not a V2/V3 pool (how=%s pool=%s) | last API reply: %s" % (how, pool, last_reply()))
        return
    if "unsupported" in info:
        lines.append("  SKIP: %s (pool=%s)" % (info["unsupported"], pool))
        return
    logs = get_logs(pool, T_V2_SWAP if info["kind"] == "v2" else T_V3_SWAP, blk - 300, blk + 1200)
    pts = []
    for lg in logs:
        sp = swap_price(lg, info)
        if sp:
            pts.append((num(lg["timeStamp"]), num(lg["blockNumber"]), num(lg["logIndex"]),
                        lg["transactionHash"].lower(), sp[0], sp[1]))
    pts.sort(key=lambda x: (x[1], x[2]))
    qusd = 1.0
    if info["quote"] == WETH:
        qusd = eth_usd(blk)
    lines.append("  pool=%s (%s) type=%s quote=%s swaps_in_window=%d eth_usd=%s" % (
        pool, how, info["kind"], {WETH: "WETH", USDC: "USDC", USDT: "USDT", DAI: "DAI"}[info["quote"]],
        len(pts), "n/a" if qusd is None else "%.0f" % qusd))
    hit = [p for p in pts if p[3] == tx_new.lower()]
    if not hit or qusd is None:
        lines.append("  SKIP: alert swap not found in logs or no USD price (%d calls)" % (CALLS[0] - c0))
        return
    ts0, b0, _, _, p0, side0 = hit[0]
    usd0 = p0 * qusd
    post = float(r[6])
    sup = info["supply"] / 10 ** info["db"] if info["supply"] else 0
    lines.append("  post_price=%.4g calc_price=%.4g ratio=%.3f side=%s" % (post, usd0, usd0 / post if post else 0, side0))
    lines.append("  post_fdv=%s calc_fdv=%s" % (r[12], "n/a" if not sup else "%.0f" % (usd0 * sup)))
    res = []
    for lab, dt in (("+12s", 12), ("+60s", 60), ("+5m", 300), ("+1h", 3600)):
        nxt = [p for p in pts if p[0] >= ts0 + dt]
        res.append("%s=%s" % (lab, pct(p0, nxt[0][4]) if nxt else "no swap"))
    after = [p[4] for p in pts if p[0] >= ts0]
    lines.append("  entry_after_delay_vs_alert: " + " ".join(res))
    if after:
        lines.append("  max_up=%s max_down=%s (4h after alert)" % (pct(p0, max(after)), pct(p0, min(after))))
    lines.append("  api_calls=%d" % (CALLS[0] - c0))


def selftest():
    def hexw(*v):
        return "0x" + "".join("%064x" % (x % (1 << 256)) for x in v)
    # V2: quote WETH is token1, buy 1000 base (18 dec) for 1 WETH -> price 0.001
    info = {"kind": "v2", "q_idx": 1, "dq": 18, "db": 18, "d0": 18, "d1": 18}
    p, side = swap_price({"data": hexw(0, 10 ** 18, 1000 * 10 ** 18, 0)}, info)
    assert abs(p - 0.001) < 1e-12 and side == "buy", (p, side)
    # V2: sell 500 base for 0.5 WETH
    p, side = swap_price({"data": hexw(500 * 10 ** 18, 0, 0, 5 * 10 ** 17)}, info)
    assert abs(p - 0.001) < 1e-12 and side == "sell", (p, side)
    # V2 with USDC (6 dec) as token0, base 9 dec: buy 10,000,000 base for 100 USDC -> 1e-5
    info = {"kind": "v2", "q_idx": 0, "dq": 6, "db": 9, "d0": 6, "d1": 9}
    p, side = swap_price({"data": hexw(100 * 10 ** 6, 0, 0, 10 ** 7 * 10 ** 9)}, info)
    assert abs(p - 1e-5) < 1e-15, p
    # V3: sqrtPrice = 2^96 -> raw 1 ; both 18 dec -> price 1
    info = {"kind": "v3", "q_idx": 1, "dq": 18, "db": 18, "d0": 18, "d1": 18}
    p, side = swap_price({"data": hexw(-10 ** 18, 10 ** 18, 2 ** 96, 0, 0)}, info)
    assert abs(p - 1) < 1e-12 and side == "buy", (p, side)
    # V3 quote=token0 : token1 per token0 = 4 -> base (token1) price in token0 = 0.25
    info = {"kind": "v3", "q_idx": 0, "dq": 18, "db": 18, "d0": 18, "d1": 18}
    p, side = swap_price({"data": hexw(10 ** 18, -4 * 10 ** 18, 2 * 2 ** 96, 0, 0)}, info)
    assert abs(p - 0.25) < 1e-12 and side == "buy", (p, side)
    # find_pool: token transfers to a pool that emitted a V2 Swap
    pool = "0x" + "ab" * 20
    tok = "0x" + "cd" * 20
    pad = "0x" + "0" * 24 + "ab" * 20
    rc = {"logs": [
        {"address": tok, "topics": [T_TRANSFER, "0x" + "0" * 24 + "11" * 20, pad], "data": "0x"},
        {"address": pool, "topics": [T_V2_SWAP, pad, pad], "data": "0x"}]}
    assert find_pool(tok, rc) == pool
    assert find_pool("0x" + "ee" * 20, rc) is None
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if not KEY:
        print("ETHERSCAN_API_KEY is missing or empty.")
        print("Fix: repo Settings > Secrets and variables > Actions > tab 'Secrets' > 'Repository secrets':")
        print("the secret name must be exactly ETHERSCAN_API_KEY (not under Variables, Environments or Dependabot).")
        print("Env names containing ETHERSCAN seen by this job:", [k for k in os.environ if "ETHERSCAN" in k.upper()])
        sys.exit(1)
    n = 10
    out = "reports/etherscan_validation.txt"
    if "--n" in sys.argv:
        try:
            n = int(sys.argv[sys.argv.index("--n") + 1])
        except (ValueError, IndexError):
            pass
    if "--out" in sys.argv:
        out = sys.argv[sys.argv.index("--out") + 1]
    t0 = time.time()
    ok, info_txt = ping()
    print("PING:", ok, info_txt)
    if not ok:
        text = ("ETHERSCAN VALIDATION v3\nPING FAILED: %s\n"
                "Meaning: the API does not accept our requests (wrong/deleted key, key not active yet, "
                "chain not allowed on the free plan, or rate limit). Nothing else was tried.\n" % info_txt)
        print(text)
        if os.path.dirname(out):
            os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as f:
            f.write(text)
        sys.exit(1)
    rows = pick(n)
    lines = ["ETHERSCAN VALIDATION v3  pairs=%d  ping=%s" % (len(rows), info_txt), ""]
    for r in rows:
        try:
            check(r, lines)
        except Exception as e:  # keep going on any single failure
            lines.append("  ERROR: %r" % (e,))
        lines.append("")
    lines.append("total_api_calls=%d elapsed_s=%.0f" % (CALLS[0], time.time() - t0))
    text = "\n".join(lines)
    print(text)
    if os.path.dirname(out):
        os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")


if __name__ == "__main__":
    main()
