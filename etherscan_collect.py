#!/usr/bin/env python3
"""
etherscan_collect.py  v1.1  (stdlib only; needs etherscan_check.py in the same folder)

Builds the on-chain dataset for the CoinRecords backtest from the Etherscan V2 API (free key).
For every token in data/coinrecords_posts.txt (random order, so a partial run is an unbiased sample):
  1. receipt of its first alert transaction -> block + the pool that traded it (V2 or V3),
  2. Swap logs of that pool from 1h before to 7 days after the first alert,
  3. 1-minute candles (only minutes with trades) + raw ticks (1 min before .. 10 min after the alert),
  4. V2 reserves at the alert block (liquidity), V3 liquidity is inside the swap logs.

Resumable: every run writes a new file data/chain/chain_<time>.txt and skips tokens already
present in any file there. Stops cleanly when the call budget or time budget is used.

  python3 etherscan_collect.py --max-calls 50000 --max-minutes 330
  python3 etherscan_collect.py --selftest

Output lines (| separated, prices are in QUOTE units: ETH for WETH pools, USD for stable pools):
  T|token|pool|type|quote|quote_dec|base_dec|supply|first_alert_id|first_block|first_ts|swaps|truncated|res_quote|res_base|calls
  K|token|ts|price|side|qty_quote|liquidity          (ticks)
  C|token|minute_ts|open|high|low|close|buys|sells|vol_quote
  S|token|reason                                      (deterministic skip, never retried)
  R|token|reason                                      (failed, retried in later runs, max 3 tries)
"""
import glob
import os
import random
import sys
import time

import etherscan_check as ec

OUTDIR = "data/chain"
QSYM = {ec.WETH: "WETH", ec.USDC: "USDC", ec.USDT: "USDT", ec.DAI: "DAI"}


def swap_detail(lg, info):
    """(price of base in quote, side, quote amount, v3 liquidity) or None."""
    sp = ec.swap_price(lg, info)
    if not sp:
        return None
    w = ec.words(lg["data"])
    q_idx, dq = info["q_idx"], info["dq"]
    if info["kind"] == "v2":
        a = [int(x, 16) for x in w[:4]]
        qa = (a[0] + a[2]) if q_idx == 0 else (a[1] + a[3])
        return sp[0], sp[1], qa / 10 ** dq, 0
    a0, a1 = ec.s256(w[0]), ec.s256(w[1])
    qa = abs(a1 if q_idx == 1 else a0)
    liq = int(w[3], 16) if len(w) > 3 else 0
    return sp[0], sp[1], qa / 10 ** dq, liq


def logs_all(addr, topic, frm, to, per_query_pages=8, max_pages=25):
    """All logs in [frm, to]; continues from the last block when 8 full pages were returned."""
    out, seen, used, cur = [], set(), 0, frm
    while used < max_pages:
        chunk = []
        for p in range(1, per_query_pages + 1):
            used += 1
            d = ec.call(dict(module="logs", action="getLogs", address=addr, topic0=topic,
                             fromBlock=cur, toBlock=to, page=p, offset=1000))
            res = d.get("result") if isinstance(d, dict) else None
            if not isinstance(res, list) or not res:
                break
            chunk += res
            if len(res) < 1000:
                break
        new = []
        for x in chunk:
            k = (ec.num(x["blockNumber"]), ec.num(x["logIndex"]))
            if k not in seen:
                seen.add(k)
                new.append(x)
        out += new
        if len(chunk) < 1000 * per_query_pages or not new:
            return out, False
        cur = ec.num(chunk[-1]["blockNumber"])
    return out, True


def reserves_at(pool, blk):
    r = ec.rpc("eth_call", to=pool, data="0x0902f1ac", tag=hex(blk))
    if isinstance(r, str) and r.startswith("0x") and len(r) >= 130:
        w = ec.words(r)
        return int(w[0], 16), int(w[1], 16)
    return None


def candles(pts):
    d = {}
    for ts, _b, _l, _t, price, side, qty, _liq in pts:
        m = ts // 60 * 60
        if m not in d:
            d[m] = [price, price, price, price, 0, 0, 0.0]
        c = d[m]
        c[1] = max(c[1], price)
        c[2] = min(c[2], price)
        c[3] = price
        c[4 if side == "buy" else 5] += 1
        c[6] += qty
    return sorted(d.items())


def g(x):
    return "%.6g" % x


def process(token, alerts, out_lines):
    """Returns None on success (lines appended) or a skip reason."""
    c0 = ec.CALLS[0]
    first = alerts[0]
    rc = ec.rpc("eth_getTransactionReceipt", txhash=first[13])
    if not isinstance(rc, dict) or not rc.get("blockNumber"):
        return "no_receipt"
    b1 = ec.num(rc["blockNumber"])
    pool = ec.find_pool(token, rc)
    if pool is None:
        return "no_pool_in_tx"
    info = ec.pair_info(pool)
    if info is None:
        return "pool_not_v2_v3"
    if "unsupported" in info:
        return "quote_not_weth_or_stable"
    topic = ec.T_V2_SWAP if info["kind"] == "v2" else ec.T_V3_SWAP
    logs, trunc = logs_all(pool, topic, b1 - 300, b1 + 50400)
    pts = []
    for lg in logs:
        d = swap_detail(lg, info)
        if d:
            pts.append((ec.num(lg["timeStamp"]), ec.num(lg["blockNumber"]), ec.num(lg["logIndex"]),
                        lg["transactionHash"].lower(), d[0], d[1], d[2], d[3]))
    if not pts:
        return "no_swaps"
    pts.sort(key=lambda x: (x[1], x[2]))
    hit = [p for p in pts if p[3] == first[13].lower()]
    ts0 = hit[0][0] if hit else pts[0][0]
    res = reserves_at(pool, b1) if info["kind"] == "v2" else None
    rq = rb = "na"
    if res:
        rq = g(res[info["q_idx"]] / 10 ** info["dq"])
        rb = g(res[1 - info["q_idx"]] / 10 ** info["db"])
    sup = info["supply"] / 10 ** info["db"] if info["supply"] else 0
    out_lines.append("|".join(["T", token, pool, info["kind"], QSYM[info["quote"]], str(info["dq"]),
                                str(info["db"]), g(sup), first[0], str(b1), str(ts0), str(len(pts)),
                                "1" if trunc else "0", rq, rb, str(ec.CALLS[0] - c0)]))
    for ts, _b, _l, _t, price, side, qty, liq in pts:
        if ts0 - 60 <= ts <= ts0 + 600:
            out_lines.append("|".join(["K", token, str(ts), g(price), side, g(qty), str(liq)]))
    for m, c in candles(pts):
        out_lines.append("|".join(["C", token, str(m)] + [g(c[0]), g(c[1]), g(c[2]), g(c[3]),
                                                           str(c[4]), str(c[5]), g(c[6])]))
    return None


FINAL = ("no_pool_in_tx", "quote_not_weth_or_stable")   # deterministic skips, never retried
MAX_TRIES = 3                                          # other failures are retried up to 3 runs


def load_done():
    done, tries = set(), {}
    for f in glob.glob(os.path.join(OUTDIR, "*.txt")):
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                if ln[:2] in ("T|", "S|"):
                    done.add(ln.split("|", 2)[1])
                elif ln[:2] == "R|":
                    t = ln.split("|", 2)[1]
                    tries[t] = tries.get(t, 0) + 1
    for t, k in tries.items():
        if k >= MAX_TRIES:
            done.add(t)
    return done


def arg(name, default):
    if name in sys.argv:
        try:
            return type(default)(sys.argv[sys.argv.index(name) + 1])
        except (ValueError, IndexError):
            pass
    return default


def selftest():
    pts = [(120, 1, 1, "a", 1.0, "buy", 2.0, 0), (130, 1, 2, "b", 3.0, "sell", 1.0, 0),
           (190, 2, 1, "c", 2.0, "buy", 1.0, 0)]
    c = dict(candles(pts))
    assert c[120] == [1.0, 3.0, 1.0, 3.0, 1, 1, 3.0] and c[180][3] == 2.0
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        ec.selftest()
        selftest()
        return
    if not ec.KEY:
        print("ETHERSCAN_API_KEY is missing or empty (see repo Settings > Secrets and variables > Actions)")
        sys.exit(1)
    max_calls = arg("--max-calls", 50000)
    max_min = arg("--max-minutes", 330)
    limit = arg("--limit-tokens", 10 ** 9)
    t0 = time.time()
    ok, txt = ec.ping()
    print("PING:", ok, txt)
    if not ok:
        sys.exit(1)
    groups = {}
    for r in ec.load_rows():
        groups.setdefault(r[4], []).append(r)
    for v in groups.values():
        v.sort(key=lambda r: r[1])
    tokens = sorted(groups)
    random.Random(11).shuffle(tokens)
    done = load_done()
    todo = [t for t in tokens if t not in done]
    print("tokens total=%d done=%d todo=%d" % (len(tokens), len(done), len(todo)))
    if not todo:
        print("ALL DONE: every token is already collected. Nothing to do.")
        return
    os.makedirs(OUTDIR, exist_ok=True)
    out = os.path.join(OUTDIR, "chain_%s.txt" % time.strftime("%Y%m%d_%H%M%S"))
    while os.path.exists(out):
        out = out.replace(".txt", "_b.txt")
    stats, bad_run, n = {}, 0, 0
    with open(out, "w", encoding="utf-8") as f:
        for tok in todo:
            if ec.CALLS[0] >= max_calls or time.time() - t0 > max_min * 60 or n >= limit:
                break
            lines = []
            try:
                reason = process(tok, groups[tok], lines)
            except ec.DailyLimit as e:
                print("Daily API cap reached, stopping cleanly:", e)
                f.write("# stopped: daily cap: %s\n" % e)
                break
            except Exception as e:  # never stop the run for one token
                reason = "error_%s" % type(e).__name__
            if reason is None:
                f.write("\n".join(lines) + "\n")
                stats["ok"] = stats.get("ok", 0) + 1
                bad_run = 0
            else:
                f.write("%s|%s|%s\n" % ("S" if reason in FINAL else "R", tok, reason))
                stats[reason] = stats.get(reason, 0) + 1
                bad_run += 1
                if bad_run >= 15:
                    alive, why = ec.ping()
                    if not alive:
                        print("API not answering, stopping:", why)
                        f.write("# stopped: API not answering: %s\n" % why)
                        break
                    bad_run = 0
            f.flush()
            n += 1
            if n % 25 == 0:
                print("tokens=%d calls=%d stats=%s" % (n, ec.CALLS[0], stats))
    left = len(todo) - n
    text = ("COLLECT v1 file=%s tokens_this_run=%d remaining=%d calls=%d minutes=%.0f\nstatus=%s"
            % (out, n, left, ec.CALLS[0], (time.time() - t0) / 60, stats))
    print(text)
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as sf:
            sf.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
