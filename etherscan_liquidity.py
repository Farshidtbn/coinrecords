#!/usr/bin/env python3
"""
etherscan_liquidity.py  v1  (stdlib only; needs etherscan_check.py and etherscan_collect.py in the same folder)

For every V2 pool found in data/chain/*.txt it downloads the pool's Sync events (every swap / add / remove
liquidity emits one) from 1 hour before to 7 days after the first alert, and stores the REAL reserve timeline.
This shows the real liquidity at any moment and the real liquidity removal (rug pulls) that swap data cannot see.

  python3 etherscan_liquidity.py --max-calls 45000 --max-minutes 330
  python3 etherscan_liquidity.py --selftest

Output (data/liq/liq_<time>.txt, | separated, human units):
  Q|token|first_rq|max_rq|last_rq|sync_events|truncated|calls    summary per token (quote reserve)
  L|token|minute_ts|rq|rb|n                                      last reserves of each minute that had events
  R|token|reason                                                 failed (retried later, max 3 tries)
V3 pools are skipped in this version (their liquidity is inside the swap logs already collected).
"""
import glob
import math
import os
import sys
import time

import etherscan_check as ec
import etherscan_collect as col

OUTDIR = "data/liq"
MAX_TRIES = 3


def load_pools():
    pools = {}
    for f in glob.glob(os.path.join(col.OUTDIR, "*.txt")):
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                if ln[:2] != "T|":
                    continue
                c = ln.rstrip("\n").split("|")
                if c[3] != "v2":
                    continue
                pools[c[1]] = {"pool": c[2], "dq": int(c[5]), "db": int(c[6]), "blk": int(c[9]),
                               "ts0": int(c[10]), "rq": None if c[13] == "na" else float(c[13])}
    return pools


def load_done():
    done, tries = set(), {}
    for f in glob.glob(os.path.join(OUTDIR, "*.txt")):
        with open(f, encoding="utf-8") as fh:
            for ln in fh:
                if ln[:2] == "Q|":
                    done.add(ln.split("|", 2)[1])
                elif ln[:2] == "R|":
                    t = ln.split("|", 2)[1]
                    tries[t] = tries.get(t, 0) + 1
    for t, k in tries.items():
        if k >= MAX_TRIES:
            done.add(t)
    return done


def pick_quote_index(syncs, blk, rq_ref, dq):
    """Which reserve is the quote token? Compare reserves near the alert block with the known quote reserve."""
    if not rq_ref or rq_ref <= 0:
        return None
    best = min(syncs, key=lambda x: abs(x[1] - blk))
    cands = []
    for idx in (0, 1):
        v = best[2 + idx] / 10 ** dq
        cands.append(abs(math.log(v / rq_ref)) if v > 0 else 1e9)
    return 0 if cands[0] <= cands[1] else 1


def parse_syncs(logs):
    out = []
    for lg in logs:
        w = ec.words(lg["data"])
        if len(w) < 2:
            continue
        out.append((ec.num(lg["timeStamp"]), ec.num(lg["blockNumber"]), int(w[0], 16), int(w[1], 16)))
    return out


def timeline(syncs, q_idx, dq, db):
    per_min = {}
    for ts, _b, r0, r1 in syncs:
        rq_raw, rb_raw = (r0, r1) if q_idx == 0 else (r1, r0)
        m = ts // 60 * 60
        prev = per_min.get(m)
        per_min[m] = [rq_raw / 10 ** dq, rb_raw / 10 ** db, (prev[2] + 1) if prev else 1]
    return sorted(per_min.items())


def process(tok, info, lines):
    c0 = ec.CALLS[0]
    logs, trunc = col.logs_all(info["pool"], ec.T_V2_SYNC, info["blk"] - 300, info["blk"] + 50400)
    if not logs:
        return "no_sync"
    syncs = parse_syncs(logs)
    if not syncs:
        return "bad_sync"
    q_idx = pick_quote_index(syncs, info["blk"], info["rq"], info["dq"])
    if q_idx is None:
        t0 = ec.eth_call(info["pool"], "0x0dfe1681")
        if not t0:
            return "no_orientation"
        q_idx = 0 if ("0x" + t0[-40:]) in ec.QUOTES else 1
    tl = timeline(syncs, q_idx, info["dq"], info["db"])
    rqs = [v[0] for _, v in tl]
    lines.append("|".join(["Q", tok, col.g(rqs[0]), col.g(max(rqs)), col.g(rqs[-1]), str(len(syncs)),
                           "1" if trunc else "0", str(ec.CALLS[0] - c0)]))
    for m, v in tl:
        lines.append("|".join(["L", tok, str(m), col.g(v[0]), col.g(v[1]), str(v[2])]))
    return None


def selftest():
    def hexw(*v):
        return "0x" + "".join("%064x" % x for x in v)
    # quote has 18 decimals, known quote reserve 10 ; reserve index 1 is the quote
    logs = [{"data": hexw(5 * 10 ** 24, 10 * 10 ** 18), "timeStamp": hex(120), "blockNumber": hex(100)},
            {"data": hexw(4 * 10 ** 24, 12 * 10 ** 18), "timeStamp": hex(130), "blockNumber": hex(101)},
            {"data": hexw(9 * 10 ** 24, 0), "timeStamp": hex(200), "blockNumber": hex(110)}]
    sy = parse_syncs(logs)
    assert pick_quote_index(sy, 100, 10.0, 18) == 1
    tl = dict(timeline(sy, 1, 18, 18))
    assert tl[120][0] == 12.0 and tl[120][2] == 2      # last reserve of that minute, 2 events
    assert tl[180][0] == 0.0                            # liquidity removed -> reserve 0
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if not ec.KEY:
        print("ETHERSCAN_API_KEY is missing or empty")
        sys.exit(1)
    max_calls = col.arg("--max-calls", 45000)
    max_min = col.arg("--max-minutes", 330)
    t0 = time.time()
    ok, txt = ec.ping()
    print("PING:", ok, txt)
    if not ok:
        sys.exit(1)
    pools = load_pools()
    done = load_done()
    todo = [t for t in sorted(pools) if t not in done]
    print("v2 pools=%d done=%d todo=%d" % (len(pools), len(done), len(todo)))
    if not todo:
        print("ALL DONE: reserve timelines already collected for every V2 pool.")
        return
    os.makedirs(OUTDIR, exist_ok=True)
    out = os.path.join(OUTDIR, "liq_%s.txt" % time.strftime("%Y%m%d_%H%M%S"))
    while os.path.exists(out):
        out = out.replace(".txt", "_b.txt")
    stats, n, bad_run = {}, 0, 0
    with open(out, "w", encoding="utf-8") as f:
        for tok in todo:
            if ec.CALLS[0] >= max_calls or time.time() - t0 > max_min * 60:
                break
            lines = []
            try:
                reason = process(tok, pools[tok], lines)
            except ec.DailyLimit as e:
                print("Daily API cap reached, stopping cleanly:", e)
                f.write("# stopped: daily cap\n")
                break
            except Exception as e:
                reason = "error_%s" % type(e).__name__
            if reason is None:
                f.write("\n".join(lines) + "\n")
                stats["ok"] = stats.get("ok", 0) + 1
                bad_run = 0
            else:
                f.write("R|%s|%s\n" % (tok, reason))
                stats[reason] = stats.get(reason, 0) + 1
                bad_run += 1
                if bad_run >= 15:
                    alive, why = ec.ping()
                    if not alive:
                        print("API not answering, stopping:", why)
                        break
                    bad_run = 0
            f.flush()
            n += 1
            if n % 50 == 0:
                print("tokens=%d calls=%d stats=%s" % (n, ec.CALLS[0], stats))
    text = "LIQUIDITY v1 file=%s tokens_this_run=%d remaining=%d calls=%d minutes=%.0f\nstatus=%s" % (
        out, n, len(todo) - n, ec.CALLS[0], (time.time() - t0) / 60, stats)
    print(text)
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as sf:
            sf.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
