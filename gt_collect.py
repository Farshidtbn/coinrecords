#!/usr/bin/env python3
"""
gt_collect.py  v3.0  (stdlib only; free GeckoTerminal public API, no key)

Forward data collector for MANY networks (Ethereum, Base, Arbitrum, BSC, Polygon, Optimism, Avalanche, Solana ...).
Each run:
  A) polls the newest pools of every network, and records every NEW pool whose liquidity is >= MIN_LIQ_A
     (liquidity, FDV, price, DEX, unique buyers/sellers of the first minutes/hour),
  B) for pools older than 25 h that were recorded with liquidity >= MIN_LIQ_B: downloads the first 24 h of
     1-minute candles + a fresh snapshot (liquidity now, unique buyers/sellers in 24 h) -> shows survivors, rugs.
Budgeted by API calls (free limit ~30 calls/minute; we pace ~27/min). Resumable. Writes plain text.

  python3 gt_collect.py --max-calls 120
  python3 gt_collect.py --stage-a-only --pages 3 --alerts     # every 5 min: discovery + Telegram alerts
  python3 gt_collect.py --stage-b-only --max-calls 120        # hourly: 24h candles + survivors snapshot
  python3 gt_collect.py --selftest

Telegram (optional, env secrets): TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (signal channel),
TELEGRAM_FEED_CHAT_ID (optional extra channel that receives EVERY new pool >= MIN_LIQ_A, like the old feed).
Signal tiers by liquidity at discovery: S >= 50k, A >= 20k, B >= 10k, C >= 5k (information only, weak edge).
Validated networks (ALERT_NETS, default eth) alert the MAIN channel. Other networks send EXPERIMENTAL (unvalidated)
alerts only to the FEED channel when liquidity >= EXP_MIN_LIQ (10k); --feed-all also sends every new pool >= 3k there.
--test-telegram sends a test message and prints Telegram's answer (to debug chat id / admin rights).
A pool is alerted only if it was created <= 30 min ago. Safety check (GoPlus, best effort, EVM only) is appended.
Alerts go ONLY for networks in ALERT_NETS (default eth only: the liquidity tiers were validated on Ethereum V2 only; on
Base/Solana launchpads "liquidity" is inflated by single-sided token value). Other networks are recorded as data and
(optionally) sent to the feed channel. Override: --alert-nets eth,bsc,base
Paging is adaptive: pages are read (up to --pages) until the newest pool already covered by the previous run is
reached (cursor in data/gt/cursor.txt), so skipped/delayed GitHub runs do not lose pools.

Files (| separated) in data/gt/:
  pools.txt       P|net|addr|created_iso|created_ts|discovered_ts|liq|fdv|price|dex|base|quote|
                    m5_buys|m5_sells|m5_buyers|m5_sellers|h1_buys|h1_sells|h1_buyers|h1_sellers|vol_h1|real_liq
                  (real_liq = 2 x quote-side money from DexScreener, -1 = unknown)
                  D|net|addr|done_ts|n_candles|liq_now|fdv_now|h24_buys|h24_sells|h24_buyers|h24_sellers|vol_h24
                  X|net|addr|reason                    (could not be completed, not retried)
  candles_YYYYMM.txt   C|net|addr|ts|open|high|low|close|volume_usd   (only minutes with volume)
"""
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://api.geckoterminal.com/api/v2"
NETS = ["eth", "base", "arbitrum", "bsc", "polygon_pos", "optimism", "avax", "solana"]
OUT = "data/gt"
UA = "Mozilla/5.0 (research data collector)"
PACE = 6.5            # keyless limit is now about 10 calls/minute
DISCOVER_BUDGET_S = 240            # a run must finish inside the 5-minute cron period
PRIORITY = ["eth", "base", "bsc", "solana", "arbitrum"]
MIN_LIQ_A = 3000.0
MIN_LIQ_B = 3000.0
CALLS = [0]
ALERT_NETS = ["eth"]
EXP_MIN_LIQ = 10000.0
MAIN_CAP = int(os.environ.get("ALERT_MAIN_CAP", "40"))      # max alerts per run to the main channel (stops floods)
FEED_CAP = int(os.environ.get("ALERT_FEED_CAP", "20"))
ROUTE_UNVERIFIED = os.environ.get("ALERT_UNVERIFIED_TO_FEED", "1") == "1"   # with a FEED channel: unverified alerts go there, tested ones stay in the main channel        # max alerts per run to the experimental feed
FOLLOW = (900, 3600, 14400, 86400, 259200, 604800, 2592000)  # follow-up replies: 15 min, 1 h, 4 h, 1 d, 3 d, 7 d, 30 d
TG_ERRORS = []
STATS = {"rotated": 0, "alerts": 0, "http429": 0}
RATES_PREV = {}
RATES = {}                 # estimated pools created per day, per network (from the age of the 20 newest)
SKIPS = []                 # (reason, net, liq, addr) for pools that passed the age/tier filters but were not posted
WARN = []                  # problems shown in status.txt
SAT = []                   # networks where the page limit was hit (coverage gap)


def public_ip():
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as r:
            return ".".join(r.read().decode().split(".")[:3]) + ".*"
    except Exception:
        return "unknown"


def status(text):
    """Last result, readable in the repo (and by the next chat)."""
    os.makedirs("reports", exist_ok=True)
    with open("reports/status.txt", "w", encoding="utf-8") as fh:
        fh.write("%s UTC\n%s\n" % (datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"), text))


def api(path, params=None, tries=5):
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for i in range(tries):
        time.sleep(PACE)
        CALLS[0] += 1
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            STATS["http429"] += e.code == 429
            time.sleep(8 * (i + 1) if e.code == 429 else 3 * (i + 1))
        except Exception:
            time.sleep(3 * (i + 1))
    return None


def f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def iso_ts(s):
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        return 0


def tx(att, win):
    t = ((att.get("transactions") or {}).get(win)) or {}
    return t.get("buys", 0), t.get("sells", 0), t.get("buyers", 0), t.get("sellers", 0)


def parse_pool(item):
    """Normalize one GeckoTerminal pool object (JSON:API style)."""
    att = item.get("attributes") or {}
    pid = item.get("id", "")
    net, _, addr = pid.partition("_")
    addr = (att.get("address") or addr).lower()
    rel = item.get("relationships") or {}
    g = lambda k: (((rel.get(k) or {}).get("data")) or {}).get("id", "")
    vol = att.get("volume_usd") or {}
    return {"net": net, "addr": addr, "created": att.get("pool_created_at", ""),
            "created_ts": iso_ts(att.get("pool_created_at", "")), "liq": f(att.get("reserve_in_usd")),
            "fdv": f(att.get("fdv_usd")), "price": att.get("base_token_price_usd") or "",
            "dex": g("dex"), "base": g("base_token"), "quote": g("quote_token"),
            "m5": tx(att, "m5"), "h1": tx(att, "h1"), "h24": tx(att, "h24"),
            "vol_h1": f(vol.get("h1")), "vol_h24": f(vol.get("h24")),
            "pc5": f((att.get("price_change_percentage") or {}).get("m5")), "pc1": f((att.get("price_change_percentage") or {}).get("h1"))}


def parse_ohlcv(js):
    lst = (((js or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    out = []
    for r in lst:
        if len(r) >= 6:
            out.append((int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])))
    return out


CHAIN_IDS = {"eth": "1", "base": "8453", "arbitrum": "42161", "bsc": "56", "polygon_pos": "137",
             "optimism": "10", "avax": "43114"}


LAST = {"id": 0}


def tg_send(chat, text, reply_to=None):
    LAST["id"] = 0
    ok = _tg_once(chat, text, reply_to)
    if not ok and TG_ERRORS and TG_ERRORS[-1].startswith(("URLError", "timed out", "TimeoutError", "ConnectionError")):
        time.sleep(3)
        ok = _tg_once(chat, text, reply_to)          # one retry on network trouble
    time.sleep(1.2)                                  # Telegram allows ~20 messages per minute per chat
    return ok


def _tg_once(chat, text, reply_to=None):
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not tok or not chat:
        TG_ERRORS.append("missing TELEGRAM_BOT_TOKEN or chat id")
        return False
    try:
        form = {"chat_id": chat, "text": text, "disable_web_page_preview": "true"}
        if reply_to:
            form["reply_to_message_id"] = str(reply_to)
            form["allow_sending_without_reply"] = "true"
        data = urllib.parse.urlencode(form).encode()
        with urllib.request.urlopen(urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % tok, data=data), timeout=30) as r:
            try:
                LAST["id"] = int(json.loads(r.read().decode())["result"]["message_id"])
            except Exception:
                LAST["id"] = 0
        return True
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode()).get("description", "")
        except Exception:
            body = ""
        TG_ERRORS.append("HTTP %s %s" % (e.code, body))
        return False
    except Exception as e:
        TG_ERRORS.append(type(e).__name__)
        return False


def goplus(net, token):
    """Best-effort safety summary; never raises."""
    cid = CHAIN_IDS.get(net)
    if not cid or not token:
        return ""
    try:
        url = "https://api.gopluslabs.io/api/v1/token_security/%s?contract_addresses=%s" % (cid, token)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=25) as r:
            res = (json.loads(r.read().decode()).get("result") or {}).get(token.lower()) or {}
        if not res:
            return "safety: no data"
        flag = lambda k: "YES" if str(res.get(k, "0")) == "1" else "no"
        try:
            top10 = sum(float(h.get("percent", 0)) for h in (res.get("holders") or [])[:10]) * 100
            locked = sum(float(h.get("percent", 0)) for h in (res.get("lp_holders") or []) if str(h.get("is_locked")) == "1") * 100
            extra = " top10_holders=%.0f%% lp_locked=%.0f%%" % (top10, locked) if res.get("holders") else ""
        except Exception:
            extra = ""
        return ("safety: honeypot=%s cannot_sell_all=%s whitelist=%s blacklist=%s hidden_owner=%s mintable=%s "
                "buy_tax=%s sell_tax=%s holders=%s open_source=%s") % (
            flag("is_honeypot"), flag("cannot_sell_all"), flag("is_whitelisted"), flag("is_blacklisted"),
            flag("hidden_owner"), flag("is_mintable"), res.get("buy_tax", "?"), res.get("sell_tax", "?"),
            res.get("holder_count", "?"), flag("is_open_source")) + extra
    except Exception:
        return "safety: check failed"


def dex_quote_liq(net, addr):
    """Real money side of a pool from DexScreener (free, ~300 req/min). Returns (quote_usd, total_usd) or None."""
    ids = {"eth": "ethereum", "bsc": "bsc", "base": "base", "arbitrum": "arbitrum", "polygon_pos": "polygon",
           "optimism": "optimism", "avax": "avalanche", "solana": "solana"}
    if net not in ids:
        return None
    try:
        url = "https://api.dexscreener.com/latest/dex/pairs/%s/%s" % (ids[net], addr)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
            pr = (json.loads(r.read().decode()).get("pairs") or [None])[0]
        pr = pr or {}
        lq = pr.get("liquidity") or {}
        pn, pu = f(pr.get("priceNative")), f(pr.get("priceUsd"))
        if not lq or pn <= 0 or pu <= 0:
            return None
        return f(lq.get("quote")) * pu / pn, f(lq.get("usd"))      # quote amount x quote token USD price
    except Exception:
        return None


LAUNCHPAD_WORDS = ("v4", "clanker", "zora", "pump", "virtuals", "flaunch", "bonding", "launch")


def is_launch(p):
    """Launchpad / single-sided pool: V4-like dex name, or FDV equal to liquidity (all supply sits in the pool)."""
    return any(w in p["dex"].lower() for w in LAUNCHPAD_WORDS) or (p["liq"] > 0 and abs(p["fdv"] - p["liq"]) <= 0.05 * p["liq"])


def verdict(safety, real_liq, p):
    m = re.search(r"sell_tax=([0-9.]+)%", safety)
    m2 = re.search(r"round trip loss ([0-9.]+)%", safety)
    tax, rt = (float(m.group(1)) if m else None), (float(m2.group(1)) if m2 else None)
    if "ACCOUNT FROZEN" in safety or "HOLDER ACCOUNT IS FROZEN" in safety:
        return "DO NOT BUY - a holder account is frozen (cannot sell)"
    if "no tokens received" in safety:
        return "DO NOT BUY - the test buy returned no tokens (pool empty, drained or blocked)"
    if any(x in safety for x in ("honeypot=YES", "SELL REVERTED", "cannot_sell_all=YES", "blacklist=YES", "FREEZE AUTHORITY SET")) or \
            (tax is not None and tax >= 30) or (rt is not None and rt >= 30):
        return "DO NOT BUY - sell test failed or very high tax"
    if rt is not None:
        return "sell test passed (own simulation, round trip loss %.1f%%) - NOT proof against rug or bots" % rt
    if tax is not None:
        return "sell test passed (honeypot.is, sell tax %.1f%%) - NOT proof against rug or bots" % tax
    m3 = re.search(r"price impact ([0-9.]+)%", safety)
    if m3 and float(m3.group(1)) >= 30:
        return "DO NOT BUY - selling about $100 on Jupiter would move the price %s%%" % m3.group(1)
    if "NO ROUTE" in safety:
        return "UNVERIFIED - no sell route found on Jupiter (maybe not indexed yet). Do not buy blind."
    if "solana sell simulation OK" in safety:
        return "sell test passed (Solana holder-wallet simulation) - NOT proof against rug or bots"
    if "DANGER:" in safety:
        return "DO NOT BUY - rugcheck reports DANGER risks"
    if "mint authority: none, freeze authority: none" in safety:
        return "PARTIAL - no mint/freeze authority (Solana), but selling was NOT simulated. Do not buy blind."
    seen = p["h1"][3] if p.get("h1") else 0
    return "UNVERIFIED - could not test selling for this pool type or network yet%s. Do not buy blind." % (
        "; weak hint: %d different sellers in 1h" % seen if seen >= 3 else "")


def trap_notes(p, real_liq, safety):
    """Warnings added to every alert (traps: fake liquidity, honeypot, rug, bots)."""
    n = []
    if real_liq is not None and p["liq"] > 0 and real_liq < 0.5 * p["liq"]:
        n.append("TRAP 1 - liquidity may be FAKE/INFLATED: shown $%.0f, real money side about $%.0f" % (p["liq"], real_liq))
    elif real_liq is None and is_launch(p):
        n.append("TRAP 1 - launchpad/V4 pool and real money unknown: the 'liquidity' number may be token value, not real money")
    if p["m5"][2] >= 10 and p["m5"][3] == 0:
        n.append("TRAP 2 - HONEYPOT suspicion: %d buyers, 0 sellers in 5 min" % p["m5"][2])
    if "honeypot=YES" in safety or "honeypot=YES" in safety.replace("(honeypot.is): ", "") or "cannot_sell_all=YES" in safety or "blacklist=YES" in safety:
        n.append("TRAP 2 - safety check says DO NOT BUY (honeypot / cannot sell / blacklist)")
    if "SELL REVERTED" in safety:
        n.append("TRAP 2 - OWN SIMULATION: SELL REVERTED = HONEYPOT, DO NOT BUY")
    m2 = re.search(r"round trip loss ([0-9.]+)%", safety)
    if m2 and float(m2.group(1)) >= 30:
        n.append("TRAP 2 - own simulation: buying and selling back loses %s%%" % m2.group(1))
    m = re.search(r"sell_tax=([0-9.]+)%", safety)
    if m and float(m.group(1)) >= 30:
        n.append("TRAP 2 - SELL TAX %s%%: most of what you get back is taken" % m.group(1))
    if p["fdv"] and p["liq"] and p["fdv"] / p["liq"] > 50:
        n.append("TRAP 3 - FDV is %.0fx the liquidity: a small sell can crash the price" % (p["fdv"] / p["liq"]))
    return "\n".join(n)


def honeypot_is(net, token):
    """Real buy+sell simulation by honeypot.is (free, keyless). Returns text and appends a row to data/gt/safety.txt."""
    cid = CHAIN_IDS.get(net)
    if cid not in ("1", "56", "8453") or not token:
        return ""
    try:
        url = "https://api.honeypot.is/v2/IsHoneypot?address=%s&chainID=%s" % (token, cid)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=25) as r:
            j = json.loads(r.read().decode())
        hp = (j.get("honeypotResult") or {}).get("isHoneypot")
        sim = j.get("simulationResult") or {}
        bt, st = sim.get("buyTax"), sim.get("sellTax")
        with open(os.path.join(OUT, "safety.txt"), "a", encoding="utf-8") as fh:
            fh.write("S|%s|%s|%d|%s|%s|%s\n" % (net, token.lower(), time.time(), hp, bt, st))
        return "sell simulation (honeypot.is): honeypot=%s buy_tax=%s%% sell_tax=%s%%" % (
            "YES" if hp else "no" if hp is not None else "?", "?" if bt is None else "%.1f" % bt, "?" if st is None else "%.1f" % st)
    except urllib.error.HTTPError as e:
        return "sell simulation: unavailable (HTTP %d)" % e.code
    except Exception as e:
        return "sell simulation: unavailable (%s)" % type(e).__name__


def own_sim(net, token, p=None):
    """Own checks: Ethereum V2/V4 and BSC/Base V2 buy+sell simulation; Solana mint checks."""
    if not token:
        return ""
    try:
        import sell_sim
        if net == "solana":
            return sell_sim.solana_text(token, p["price"] if p else None)
        if net == "eth" and p is not None and "v4" in p["dex"].lower():
            return sell_sim.text_v4(sell_sim.rpc_url(), p["addr"], p["created_ts"])
        if net in ("eth", "bsc", "base"):
            return sell_sim.text_chain(net, token, p["dex"] if p else "")
    except Exception:
        return ""
    return ""


def tier(liq):
    return "S" if liq >= 50000 else "A" if liq >= 20000 else "B" if liq >= 10000 else "C" if liq >= 5000 else ""


EVM_DEX = ("uniswap", "pancake", "sushi", "aerodrome", "velodrome", "camelot", "quickswap", "baseswap", "biswap", "apeswap", "trader")


def dex_ver(dex):
    """V2/V3/V4 only for EVM AMMs; other names (Solana etc.) are cleaned so they work as hashtags."""
    d = dex.lower()
    if any(k in d for k in EVM_DEX):
        return "V4" if "v4" in d else "V3" if "v3" in d else "V2" if "v2" in d else re.sub(r"[^A-Za-z0-9]+", "_", dex)
    return re.sub(r"[^A-Za-z0-9]+", "_", dex)


def pct(x):
    """Price-change text; absurd values of very young thin pools are not shown as numbers."""
    return "%+.0f%%" % x if abs(x) <= 1000 else ">1000% (thin pool, ignore)"


def money(x):
    return "$" + format(int(round(x)), ",")


def profile_line(p, real_liq, safety, vd):
    """Compares the pool with the ONLY profile that was backtested (2024: V2, new token, real money >= 20k, sell test passed)."""
    why = []
    if dex_ver(p["dex"]) != "V2":
        why.append("pool type %s (only V2 was backtested)" % dex_ver(p["dex"]))
    if "TOKEN: NEW" not in safety:
        why.append("token not confirmed NEW")
    R = real_liq if real_liq is not None else (None if is_launch(p) else p["liq"])
    if R is None or R < 20000:
        why.append("real money %s (best band was $20k-50k)" % ("unknown" if R is None else money(R)))
    if not vd.startswith("sell test passed"):
        why.append("selling was not proven")
    return "MATCHES the backtested profile (V2 + new token + real money >= $20k + sell test passed)" if not why else "NOT the backtested profile: " + "; ".join(why)


def check_lines(safety):
    out = []
    for x in safety.split("\n"):
        x = x.strip()
        if not x or x.startswith("TOKEN"):
            continue
        if x.startswith("safety:"):
            x = "GoPlus " + x[len("safety:"):].strip()
        elif x.startswith("sell simulation (honeypot.is)"):
            x = "honeypot.is " + x.split("):", 1)[1].strip()
        elif x.startswith("sell simulation: unavailable"):
            x = "honeypot.is: n/a " + x.split("unavailable", 1)[1].strip()
        elif x.startswith("own sell simulation"):
            x = "own sell sim" + x[len("own sell simulation"):]
        out.append("  - " + x)
    return out or ["  - n/a"]


def alert_text(p, net, safety, real_liq=None, step=1):
    t = tier(real_liq if real_liq is not None else p["liq"])
    age = max(0, int((time.time() - p["created_ts"]) / 60)) if p["created_ts"] else None
    tok = p["base"].partition("_")[2]
    vd = verdict(safety, real_liq, p)
    tline = next((x[len("TOKEN:"):].strip() for x in safety.split("\n") if x.startswith("TOKEN:")), "n/a (age unknown)")
    R = (real_liq if real_liq is not None else (None if is_launch(p) else p["liq"]))
    if real_liq is not None:
        real = money(real_liq) + (" | reported liquidity %s (inflated x%.0f)" % (money(p["liq"]), p["liq"] / real_liq) if real_liq > 0 and p["liq"] > 5 * real_liq else " | reported liquidity %s" % money(p["liq"]))
    else:
        real = "n/a | reported liquidity %s (NOT reliable)" % money(p["liq"]) if is_launch(p) else money(p["liq"]) + " (reported)"
    size = "n/a (real money unknown)" if not R else "~1%% impact: %s | 2%%: %s | 4%%: %s  (one way; selling back costs the same again)" % (
        money(R / 2 * 0.00499), money(R / 2 * 0.00995), money(R / 2 * 0.0198))
    ratio = ("%.0fx real money" % (p["fdv"] / real_liq)) if real_liq and real_liq > 0 and p["fdv"] else "n/a"
    risks = [x.split(" - ", 1)[1] if " - " in x else x for x in trap_notes(p, real_liq, safety).split("\n") if x.strip()]
    tags = "#%s #%s #t_%s" % (net.upper(), dex_ver(p["dex"]), tok[2:8] if tok else "x")
    lines = ["[%s] %s %s new pool  (1/%d)" % (t or "feed", net.upper(), dex_ver(p["dex"]), len(FOLLOW) + 1),
             "Verdict   : " + vd,
             "Profile   : " + profile_line(p, real_liq, safety, vd),
             "Token     : " + tline,
             "Real money: " + real,
             "FDV       : %s (%s)" % (money(p["fdv"]) if p["fdv"] else "n/a", ratio),
             "Age       : %s" % ("%d min" % age if age is not None else "n/a"),
             "DEX       : " + p["dex"],
             "Trades    : 5m buyers/sellers %s/%s | 1h %s/%s" % (p["m5"][2], p["m5"][3], p["h1"][2], p["h1"][3]),
             "Price chg : 5m %s | 1h %s" % (pct(p.get("pc5", 0)), pct(p.get("pc1", 0))),
             "Max size  : " + size,
             "Checks    :"] + check_lines(safety) + [
             "Risks     : " + ("; ".join(risks) if risks else "none flagged by the checks"),
             "Tags      : " + tags,
             "Token addr: " + (tok or "n/a"),
             "Pool addr : " + p["addr"],
             "Link      : https://www.geckoterminal.com/%s/pools/%s" % (net, p["addr"]),
             "Reminder  : every new token can be rugged; small size, private RPC, real fill is worse than the chart."]
    return "\n".join(lines)


ALERTS = os.path.join(OUT, "alerts.txt")


def load_alerts():
    rows = []
    if os.path.exists(ALERTS):
        for ln in open(ALERTS, encoding="utf-8"):
            c = ln.rstrip("\n").split("|")
            if c[0] == "A" and len(c) >= 9:
                rows.append(c)
    return rows


def age_label(sec):
    return "%d min" % (sec // 60) if sec < 3600 else "%d h" % (sec // 3600) if sec < 86400 else "%d d" % (sec // 86400)


def save_alerts(rows):
    act = [c for c in rows if int(c[8]) <= len(FOLLOW)]
    done = [c for c in rows if int(c[8]) > len(FOLLOW)]
    if done:                                           # finished chains go to an archive, the active file stays small
        with open(os.path.join(OUT, "alerts_done.txt"), "a", encoding="utf-8") as fh:
            for c in done:
                fh.write("|".join(c) + "\n")
    with open(ALERTS, "w", encoding="utf-8") as fh:
        for c in act[-3000:]:
            fh.write("|".join(c) + "\n")


def record_alert(net, p, chat, msg_id, real=None):
    if msg_id:
        rows = load_alerts()
        rows.append(["A", net, p["addr"], str(int(time.time())), str(p["price"] or 0), "%.0f" % p["liq"], chat,
                     str(msg_id), "1", p["base"].partition("_")[2], dex_ver(p["dex"]), "%.0f" % p["fdv"],
                     "%.0f" % real if real is not None else "-1", "0"])
        save_alerts(rows)


def watch_alerts(chat, max_n=40):
    """Every run (5 min): alerts younger than 1 h get a cheap DexScreener check of the REAL money in the pool.
    If it fell below half, a reply is posted at once (rug warning) - once per alert."""
    rows, n = load_alerts(), 0
    for c in rows:
        if len(c) < 14 or c[6] != chat or c[13] != "0" or f(c[12]) <= 0:
            continue
        age = time.time() - int(c[3])
        if age < 240 or age > 3600 or n >= max_n:
            continue
        dq = dex_quote_liq(c[1], c[2])
        n += 1
        time.sleep(0.25)
        if not dq:
            continue
        now_real, was = dq[0] * 2, f(c[12])
        if now_real < 0.5 * was:
            txt = "\n".join(["#%s #%s #t_%s  WATCH %d min after the alert" % (c[1].upper(), c[10] if len(c) > 10 else "", (c[9][2:8] if len(c) > 9 else "x"), age // 60),
                              "Real money: %s (alert %s, %+.0f%%)" % (money(now_real), money(was), 100 * (now_real / was - 1)),
                              "Status    : REAL MONEY FELL BELOW HALF - possible RUG, consider exiting now"])
            c[13] = "1"
            if not tg_send(chat, txt, reply_to=int(c[7])):
                outbox_add("watch", chat, txt, {}, reply_to=int(c[7]))
            elif LAST["id"]:
                c[7] = str(LAST["id"])
    save_alerts(rows)
    return n


OUTBOX = os.path.join(OUT, "outbox.txt")
DROPPED = []


def outbox_add(kind, chat, text, meta=None, reply_to=None):
    """Nothing is lost: a message that could not be sent now (failure, cap) waits here and is retried in the next runs."""
    rec = {"t": int(time.time()), "k": kind, "c": chat, "x": text, "m": meta or {}, "r": reply_to, "n": 0}
    with open(OUTBOX, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def after_send(r):
    m = r["m"]
    if r["k"] == "alert" and LAST["id"]:
        record_alert(m["net"], {"addr": m["addr"], "price": m["price"], "liq": m["liq"], "fdv": m["fdv"],
                                "base": "x_" + m["tok"], "dex": m["dex"]}, m.get("chat", r["c"]), LAST["id"], m.get("real"))
    elif r["k"] == "followup" and LAST["id"]:
        rows = load_alerts()
        for c in rows:
            if c[1] == m["net"] and c[2] == m["addr"]:
                c[7], c[8] = str(LAST["id"]), str(m["step"])
        save_alerts(rows)


def outbox_flush(budget_s=120):
    if not os.path.exists(OUTBOX):
        return 0
    rows = []
    for ln in open(OUTBOX, encoding="utf-8"):
        try:
            rows.append(json.loads(ln))
        except Exception:
            pass
    keep, n, start = [], 0, time.time()
    for r in rows:
        if time.time() - r["t"] > 6 * 3600 or r["n"] >= 6:
            DROPPED.append(r)                                   # too old or failed 6 times: counted in status.txt
        elif time.time() - start > budget_s:
            keep.append(r)                                      # time is over: stays queued for the next run
        else:
            late = int((time.time() - r["t"]) / 60)
            if tg_send(r["c"], (("[DELAYED %d min] " % late) if late >= 5 else "") + r["x"], reply_to=r["r"]):
                n += 1
                after_send(r)
            else:
                r["n"] += 1
                keep.append(r)
    with open(OUTBOX, "w", encoding="utf-8") as fh:
        for r in keep:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    STATS["queued"] = len(keep)
    return n


def find_token_alert(net, tok, chat):
    """Latest alert of the SAME TOKEN within 24 h (a second pool of a token is a reply, not a new alert)."""
    best = None
    for c in load_alerts():
        if c[1] == net and len(c) > 9 and c[9] == tok and c[6] == chat and time.time() - int(c[3]) < 86400:
            best = c
    return best


def token_age(net, tok, pool_ts):
    """Ethereum only (Etherscan V2, key from the secret): when the token contract was created. Field names unverified."""
    key = os.environ.get("ETHERSCAN_API_KEY", "")
    if net != "eth" or not key or not tok:
        return ""
    try:
        url = "https://api.etherscan.io/v2/api?chainid=1&module=contract&action=getcontractcreation&contractaddresses=%s&apikey=%s" % (tok, key)
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
            res = (json.loads(r.read().decode()).get("result") or [None])[0] or {}
        ts = int(res.get("timestamp") or 0)
        if not ts:
            return ""
        gap = (pool_ts - ts) / 60.0 if pool_ts else None
        if gap is not None and gap <= 60:
            return "TOKEN: NEW - contract created %.0f min before this pool" % max(gap, 0)
        return "TOKEN: OLD - contract is %s old, this is a NEW POOL of an existing token" % age_label(int(time.time() - ts))
    except Exception:
        return ""


def digest(chat):
    """Once per hour: what was NOT posted and why (so negatives are visible in the channel too)."""
    path = os.path.join(OUT, "digest.txt")
    last = float(open(path).read() or 0) if os.path.exists(path) else 0
    rows = []
    kp = os.path.join(OUT, "skips.txt")
    if SKIPS:
        with open(kp, "a", encoding="utf-8") as fh, open(os.path.join(OUT, "skipped_all.txt"), "a", encoding="utf-8") as fa:
            for r_ in SKIPS:
                row = "K|%d|%s|%s|%.0f|%s\n" % (time.time(), r_[0], r_[1], r_[2], r_[3])
                fh.write(row)
                fa.write(row)
    if time.time() - last < 3500 or not os.path.exists(kp) or not chat:
        return
    now = time.time()
    for ln in open(kp, encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "K" and now - int(c[1]) <= 3600:
            rows.append(c)
    open(kp, "w", encoding="utf-8").write("".join("|".join(c) + "\n" for c in rows))      # keep only the last hour
    if not rows:
        open(path, "w").write(str(now))
        return
    by = {}
    for c in rows:
        by.setdefault(c[2], []).append(c)
    top = sorted(rows, key=lambda c: -float(c[4]))[:3]
    txt = "DIGEST last hour - pools that passed the filters but were NOT posted:\n" + "\n".join(
        "- %d x %s" % (len(v), k) for k, v in by.items()) + "\nlargest not posted:\n" + "\n".join(
        "%s $%s https://www.geckoterminal.com/%s/pools/%s" % (c[3].upper(), c[4], c[3], c[5]) for c in top)
    if not tg_send(chat, txt):
        outbox_add("digest", chat, txt)
    open(path, "w").write(str(now))


def followups(chat, max_n=8):
    """Step 2/3 = 1 h and 4 h after the alert, sent as a REPLY to the previous message of the same token."""
    rows, n = load_alerts(), 0
    for c in rows:
        step, age = int(c[8]), time.time() - int(c[3])
        if c[6] != chat or step > len(FOLLOW) or age < FOLLOW[step - 1] or n >= max_n:
            continue
        js = api("/networks/%s/pools/%s" % (c[1], c[2]))
        item = (js or {}).get("data")
        n += 1
        if not item:
            continue
        p = parse_pool(item)
        px0, px1 = f(c[4]), f(p["price"])
        chg = ("%+.0f%% (x%.2f)" % (100 * (px1 / px0 - 1), px1 / px0)) if px0 > 0 and px1 > 0 else "?"
        liq0 = f(c[5])
        dead = (liq0 > 0 and p["liq"] < 0.05 * liq0) or (px0 > 0 and px1 > 0 and px1 / px0 < 0.02) or px1 <= 0
        flag = ("DEAD - liquidity or price is practically zero (rug / abandoned)" if dead else
                "WARNING: liquidity fell below half of the alert value" if liq0 > 0 and p["liq"] < 0.5 * liq0 else
                "WARNING: price is down more than 70%" if px0 > 0 and px1 > 0 and px1 / px0 < 0.3 else "still trading")
        tag = "#%s #%s #t_%s" % (c[1].upper(), c[10] if len(c) > 10 else "", (c[9][2:8] if len(c) > 9 else "x"))
        fdv0 = f(c[11]) if len(c) > 11 else 0
        nolq = liq0 > 0 and p["liq"] < 0.05 * liq0
        price_txt = "n/a (no liquidity: the last price cannot be sold)" if nolq or px1 <= 0 else chg + "   (x = times the alert price)"
        txt = "\n".join(["%s  (%d/%d) update after %s" % (tag, step + 1, len(FOLLOW) + 1, age_label(FOLLOW[step - 1])),
                          "Price     : " + price_txt,
                          "FDV       : %s (alert %s)" % (money(p["fdv"]), money(fdv0)),
                          "Liquidity : %s (alert %s)" % (money(p["liq"]), money(liq0)),
                          "Trades    : 1h buyers/sellers %s/%s | 1h price change %s" % (p["h1"][2], p["h1"][3], pct(p.get("pc1", 0))),
                          "Status    : " + flag])
        with open(os.path.join(OUT, "followups.txt"), "a", encoding="utf-8") as fh:   # track record of EVERY alert (also dead ones)
            fh.write("F|%s|%s|%s|%d|%d|%s|%.0f|%.0f|%s|%s|%s\n" % (c[1], c[2], c[3], step + 1, age, p["price"], p["fdv"], p["liq"], p["h1"][2], p["h1"][3], "dead" if dead else "alive"))
        nxt = len(FOLLOW) + 1 if dead else step + 1             # only DEAD tokens stop; everything else keeps being followed
        if dead:
            txt += "\nENDED - no more updates (dead token)"
        if tg_send(chat, txt, reply_to=int(c[7])):
            if LAST["id"]:
                c[7], c[8] = str(LAST["id"]), str(nxt)
        else:
            outbox_add("followup", chat, txt, {"net": c[1], "addr": c[2], "step": nxt}, reply_to=int(c[7]))
    save_alerts(rows)
    return n


def load_state():
    seen, done = set(), set()
    pending = {}
    p = os.path.join(OUT, "pools.txt")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            for ln in fh:
                c = ln.rstrip("\n").split("|")
                if ln[:2] == "P|" and len(c) >= 8:
                    key = (c[1], c[2])
                    seen.add(key)
                    pending[key] = (int(c[4] or 0), float(c[6] or 0))
                elif ln[:2] in ("D|", "X|"):
                    done.add((c[1], c[2]))
    return seen, done, pending


def approved_markets():
    """Markets (net/dex) that lab.py proved on paper trading; they may alert the MAIN channel."""
    p = os.path.join(OUT, "alert_markets.txt")
    return {x.strip() for x in open(p, encoding="utf-8")} if os.path.exists(p) else set()


def load_cursor():
    cur = {}
    p = os.path.join(OUT, "cursor.txt")
    if os.path.exists(p):
        for ln in open(p, encoding="utf-8"):
            c = ln.strip().split("|")
            if len(c) == 2:
                cur[c[0]] = int(c[1])
    return cur


def save_cursor(cur):
    with open(os.path.join(OUT, "cursor.txt"), "w", encoding="utf-8") as fh:
        for k, v in sorted(cur.items()):
            fh.write("%s|%d\n" % (k, v))


def candles_file():
    return os.path.join(OUT, "candles_%s.txt" % datetime.now(timezone.utc).strftime("%Y%m"))


def all_networks():
    """All GeckoTerminal network ids, cached for 24 h in data/gt/networks.txt."""
    p = os.path.join(OUT, "networks.txt")
    old = []
    if os.path.exists(p):
        ln = open(p, encoding="utf-8").read().split()
        old = ln[1:]
        if old and time.time() - float(ln[0]) < 86400:
            return old
    ids = []
    for page in range(1, 8):
        data = (api("/networks", {"page": page}) or {}).get("data") or []
        ids += [x["id"] for x in data if x.get("id")]
        if len(data) < 100:
            break
    if len(ids) < len(old):
        return old
    if ids:
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("%d\n%s\n" % (time.time(), "\n".join(ids)))
    return ids


def rotation():
    """Priority networks first, then all others starting where the previous run stopped."""
    rest = [n for n in all_networks() if n not in PRIORITY]
    p = os.path.join(OUT, "rotation.txt")
    i = int(open(p).read() or 0) % max(1, len(rest)) if os.path.exists(p) else 0
    return PRIORITY + rest[i:] + rest[:i], i, len(rest)


def prev_rates():
    r = {}
    path = os.path.join(OUT, "rates.txt")
    if os.path.exists(path):
        for ln in open(path, encoding="utf-8"):
            c = ln.strip().split("|")
            if c[0] == "R" and len(c) >= 4:
                r[c[1]] = float(c[3])
    return r


def need_pages(net, default, rates):
    """Pages to read per run: enough for the pools created in ~10 minutes (x1.5 safety), from the measured rate."""
    if net in rates:
        return min(10, max(1, math.ceil(rates[net] / 144.0 * 1.5 / 20)))
    return default if net in PRIORITY else 1


def stage_a(nets, pages, seen, out, alerts=False, alert_nets=None):
    alert_nets = alert_nets or ALERT_NETS
    cursor = load_cursor()
    approved = approved_markets()
    new = 0
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    feed = os.environ.get("TELEGRAM_FEED_CHAT_ID", "")
    WARN.clear()
    if alerts and (chat or feed):
        outbox_flush(100)
    if alerts and not chat:
        WARN.append("WARNING: secret TELEGRAM_CHAT_ID is empty or missing - NO alert can be sent")
    if alerts and not os.environ.get("TELEGRAM_BOT_TOKEN", ""):
        WARN.append("WARNING: secret TELEGRAM_BOT_TOKEN is empty or missing - NO alert can be sent")
    sent = 0
    main_n = feed_n = 0
    start, rotated = time.time(), 0
    SAT.clear()
    SKIPS.clear()
    RATES_PREV.update(prev_rates())
    for net in nets:
        if time.time() - start > DISCOVER_BUDGET_S:
            break
        rotated += net not in PRIORITY
        cursor_new = 0
        last = cursor.get(net, 0)
        for page in range(1, need_pages(net, pages, RATES_PREV) + 1):
            js = api("/networks/%s/new_pools" % net, {"page": page})
            data = (js or {}).get("data") or []
            if not data:
                break
            parsed = [parse_pool(it) for it in data]
            newest = max([x["created_ts"] for x in parsed] + [0])
            if page == 1 and len(parsed) >= 10:                       # 20 newest pools span T seconds -> rate per day
                ages = [x["created_ts"] for x in parsed if x["created_ts"]]
                if ages:
                    RATES[net] = len(ages) / max(60.0, time.time() - min(ages)) * 86400
            cursor_new = max(cursor_new, newest) if page > 1 else newest
            for p in parsed:
                key = (net, p["addr"])
                if key in seen or not p["addr"] or p["liq"] < MIN_LIQ_A:
                    continue
                seen.add(key)
                m5, h1 = p["m5"], p["h1"]
                dq = dex_quote_liq(net, p["addr"]) if time.time() - start < DISCOVER_BUDGET_S else None
                real = dq[0] * 2 if dq else None
                time.sleep(0.25)
                out.write("|".join(["P", net, p["addr"], p["created"], str(p["created_ts"]),
                                    str(int(time.time())), "%.0f" % p["liq"], "%.0f" % p["fdv"], str(p["price"]),
                                    p["dex"], p["base"], p["quote"],
                                    *[str(x) for x in m5], *[str(x) for x in h1], "%.0f" % p["vol_h1"],
                                    "%.0f" % (real if real is not None else -1)]) + "\n")
                new += 1
                if alerts:
                    fresh = p["created_ts"] and time.time() - p["created_ts"] <= 1800
                    tok = p["base"].partition("_")[2]
                    if feed and "--feed-all" in sys.argv:
                        tg_send(feed, "new pool %s $%.0f %s" % (net, p["liq"], p["addr"]))
                    if fresh and tier(p["liq"]) and is_launch(p) and real is None:
                        SKIPS.append(("launchpad pool, real money unknown", net, p["liq"], p["addr"]))
                    if fresh and tier(p["liq"]) and not (is_launch(p) and real is None):
                        if tier(real if real is not None else p["liq"]):
                            is_main = net in alert_nets or "%s/%s" % (net, p["dex"]) in approved
                            want_main = bool(is_main and chat)
                            want_feed = bool((not is_main) and feed and p["liq"] >= EXP_MIN_LIQ)
                            dest = chat if want_main else feed if want_feed else None
                            if dest:
                                prev = find_token_alert(net, tok, dest) if want_main else None
                                label = "" if want_main else "[EXPERIMENTAL - this market is not proven yet]\n"
                                if prev:                                # same token, another pool: a reply, not a new alert
                                    txt = "#%s #t_%s ANOTHER POOL for the same token: %s | liquidity $%.0f | real money side: %s\nhttps://www.geckoterminal.com/%s/pools/%s" % (
                                        net.upper(), tok[2:8], dex_ver(p["dex"]), p["liq"], ("$%.0f" % real) if real is not None else "unknown", net, p["addr"])
                                    if not tg_send(dest, txt, reply_to=int(prev[7])):
                                        outbox_add("extra", dest, txt, {}, reply_to=int(prev[7]))
                                    continue
                                safety_s = (goplus(net, tok) + "\n" + honeypot_is(net, tok) + "\n" + own_sim(net, tok, p)
                                            + "\n" + token_age(net, tok, p["created_ts"]))
                                if want_main and feed and ROUTE_UNVERIFIED and verdict(safety_s, real, p).startswith(("UNVERIFIED", "PARTIAL")):
                                    dest, label = feed, "[UNVERIFIED - data only: selling was not proven]\n"      # main channel keeps only tested ones
                                now_n = main_n if want_main else feed_n
                                cap = MAIN_CAP if want_main else FEED_CAP
                                txt = alert_text(p, net, safety_s, real)
                                meta = {"net": net, "addr": p["addr"], "price": p["price"] or 0, "liq": p["liq"], "fdv": p["fdv"], "tok": tok, "dex": p["dex"], "real": real}
                                if now_n < cap and tg_send(dest, label + txt):
                                    sent += 1
                                    if want_main:
                                        main_n += 1
                                        record_alert(net, p, dest, LAST["id"], real)
                                    else:
                                        feed_n += 1
                                else:                                   # cap reached or send failed: queued, retried next run (nothing is lost)
                                    outbox_add("alert" if want_main else "feed", dest, label + txt, dict(meta, chat=dest))
            out.flush()
            oldest = min([x["created_ts"] for x in parsed if x["created_ts"]] + [10 ** 12])
            if last and oldest <= last:
                break            # reached pools already covered by the previous run
        else:
            if last:
                SAT.append(net)  # last page was still all new: pools between runs may have been missed
        if cursor_new:
            cursor[net] = max(cursor_new, last)
    if alerts and (chat or feed):
        for ch in dict.fromkeys([x for x in (chat, feed) if x]):
            followups(ch)
            watch_alerts(ch)
        if chat:
            digest(chat)
    save_cursor(cursor)
    if RATES:
        merged = dict(RATES_PREV)
        for n_, r_ in RATES.items():
            merged[n_] = 0.5 * merged[n_] + 0.5 * r_ if n_ in merged else r_          # smoothed pools/day
        with open(os.path.join(OUT, "rates.txt"), "w", encoding="utf-8") as fh:
            for n_, r_ in sorted(merged.items()):
                fh.write("R|%s|%d|%.0f\n" % (n_, time.time(), r_))
    STATS.update(rotated=rotated, alerts=sent)
    return new


def stage_b(budget_calls, done, pending, out):
    now = int(time.time())
    due = [(liq, key, cts) for key, (cts, liq) in pending.items()
           if key not in done and cts and now - cts >= 25 * 3600 and now - cts <= 20 * 86400 and liq >= MIN_LIQ_B]
    due.sort(reverse=True)
    n = 0
    cf = None
    for liq, (net, addr), cts in due:
        if CALLS[0] >= budget_calls:
            break
        candles, before = [], cts + 86400
        for _ in range(3):
            js = api("/networks/%s/pools/%s/ohlcv/minute" % (net, addr),
                     {"aggregate": 1, "before_timestamp": before, "limit": 1000, "currency": "usd"})
            part = parse_ohlcv(js)
            if not part:
                break
            candles += part
            oldest = min(x[0] for x in part)
            if oldest <= cts:
                break
            before = oldest
        snap = api("/networks/%s/pools/%s" % (net, addr))
        sp = parse_pool((snap or {}).get("data") or {}) if snap else None
        keep = sorted(set(x for x in candles if cts - 60 <= x[0] <= cts + 86400 and x[5] > 0))
        if not keep and not sp:
            out.write("X|%s|%s|no_data\n" % (net, addr))
            done.add((net, addr))
            out.flush()
            continue
        if cf is None:
            cf = open(candles_file(), "a", encoding="utf-8")
        for ts, o, h, l, c, v in keep:
            cf.write("C|%s|%s|%d|%.10g|%.10g|%.10g|%.10g|%.2f\n" % (net, addr, ts, o, h, l, c, v))
        cf.flush()
        h24 = sp["h24"] if sp else (0, 0, 0, 0)
        out.write("|".join(["D", net, addr, str(now), str(len(keep)), "%.0f" % (sp["liq"] if sp else -1),
                            "%.0f" % (sp["fdv"] if sp else -1), *[str(x) for x in h24],
                            "%.0f" % (sp["vol_h24"] if sp else 0)]) + "\n")
        out.flush()
        done.add((net, addr))
        n += 1
    if cf:
        cf.close()
    return n, len(due)


def stage_c(budget_calls, out):
    """Days 2-7 for pools whose 24 h data exists: 15-minute candles (1 call per pool) -> data/gt/long_YYYYMM.txt."""
    now = int(time.time())
    have, cand = set(), []
    for p in (os.path.join(OUT, f) for f in os.listdir(OUT) if f.startswith("long_")):
        for ln in open(p, encoding="utf-8"):
            c = ln.split("|", 3)
            if c[0] == "H":
                have.add((c[1], c[2]))
    pools = {}
    for ln in open(os.path.join(OUT, "pools.txt"), encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and len(c) > 6:
            pools[(c[1], c[2])] = (int(c[4] or 0), float(c[6]))
    for ln in open(os.path.join(OUT, "pools.txt"), encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "D" and (c[1], c[2]) in pools and (c[1], c[2]) not in have:
            cts, liq = pools[(c[1], c[2])]
            if cts and now - cts >= 8 * 86400 and now - cts <= 30 * 86400 and liq >= MIN_LIQ_B:
                cand.append((liq, c[1], c[2], cts))
    cand.sort(reverse=True)
    n = 0
    path = os.path.join(OUT, "long_%s.txt" % datetime.now(timezone.utc).strftime("%Y%m"))
    with open(path, "a", encoding="utf-8") as fh:
        for liq, net, addr, cts in cand:
            if CALLS[0] >= budget_calls:
                break
            js = api("/networks/%s/pools/%s/ohlcv/minute" % (net, addr),
                     {"aggregate": 15, "before_timestamp": cts + 7 * 86400, "limit": 700, "currency": "usd"})
            rows = [x for x in parse_ohlcv(js) if cts <= x[0] <= cts + 7 * 86400 and x[5] > 0]
            fh.write("H|%s|%s|%d\n" % (net, addr, len(rows)))
            for ts, o, h, l, c_, v in sorted(rows):
                fh.write("L|%s|%s|%d|%.10g|%.10g|%.10g|%.10g|%.2f\n" % (net, addr, ts, o, h, l, c_, v))
            fh.flush()
            n += 1
    return n


def arg(name, default):
    if name in sys.argv:
        try:
            return type(default)(sys.argv[sys.argv.index(name) + 1])
        except (ValueError, IndexError):
            pass
    return default


def selftest():
    item = {"id": "eth_0xABCDEF0000000000000000000000000000000001", "type": "pool",
            "attributes": {"address": "0xABCDEF0000000000000000000000000000000001", "name": "X / WETH",
                           "pool_created_at": "2026-05-27T15:05:59Z", "fdv_usd": "46060.39",
                           "base_token_price_usd": "0.00012", "reserve_in_usd": "14348.47",
                           "transactions": {"m5": {"buys": 5, "sells": 1, "buyers": 5, "sellers": 1},
                                            "h1": {"buys": 9, "sells": 3, "buyers": 7, "sellers": 3},
                                            "h24": {"buys": 33, "sells": 21, "buyers": 20, "sellers": 15}},
                           "volume_usd": {"h1": "3191.9", "h24": "9000"}},
            "relationships": {"dex": {"data": {"id": "uniswap_v2"}}, "base_token": {"data": {"id": "eth_0xaa"}},
                              "quote_token": {"data": {"id": "eth_0xbb"}}}}
    p = parse_pool(item)
    assert p["net"] == "eth" and p["addr"] == "0xabcdef0000000000000000000000000000000001"
    assert abs(p["liq"] - 14348.47) < 1e-6 and p["m5"] == (5, 1, 5, 1) and p["h24"] == (33, 21, 20, 15)
    assert p["created_ts"] == 1779894359 or p["created_ts"] > 1e9
    js = {"data": {"attributes": {"ohlcv_list": [[200, 1, 2, 0.5, 1.5, 10], [140, 1, 1, 1, 1, 0]]}}}
    assert parse_ohlcv(js) == [(200, 1.0, 2.0, 0.5, 1.5, 10.0), (140, 1.0, 1.0, 1.0, 1.0, 0.0)]
    assert iso_ts("bad") == 0
    assert tier(60000) == "S" and tier(25000) == "A" and tier(12000) == "B" and tier(6000) == "C" and tier(4000) == ""
    assert "Reminder" in alert_text(p, "eth", "safety: ok") and "Verdict" in alert_text(p, "eth", "") and "[B]" in alert_text(p, "eth", "safety: ok") and "geckoterminal.com/eth/pools/0xabc" in alert_text(p, "eth", "")
    print("selftest OK")


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    if "--test-telegram" in sys.argv:
        res = []
        for name in ("TELEGRAM_CHAT_ID", "TELEGRAM_FEED_CHAT_ID"):
            chat = os.environ.get(name, "")
            if not chat:
                res.append("%s: secret is empty or missing" % name)
                continue
            ok = tg_send(chat, "Test message from GitHub (%s). If you see this, alerts can reach this chat." % name)
            res.append("%s: %s %s" % (name, "OK sent" if ok else "FAILED", "" if ok else TG_ERRORS[-1:]))
        print("\n".join(res))
        status("TELEGRAM TEST\n" + "\n".join(res))
        return
    max_calls = arg("--max-calls", 120)
    pages = arg("--pages", 5)
    os.makedirs(OUT, exist_ok=True)
    rot_i = rot_n = 0
    if "--networks" in sys.argv:
        nets = arg("--networks", ",").split(",")
    elif "--all-networks" in sys.argv:
        nets, rot_i, rot_n = rotation()
    else:
        nets = NETS
    if "--shard" in sys.argv:             # e.g. --shard 2/3 : this machine/account scans every 3rd network, starting at 2nd
        i, n_ = [int(x) for x in arg("--shard", "1/1").split("/")]
        nets = [x for j, x in enumerate(nets) if j % n_ == i - 1]
    seen, done, pending = load_state()
    with open(os.path.join(OUT, "pools.txt"), "a", encoding="utf-8") as out:
        if os.path.getsize(os.path.join(OUT, "pools.txt")) == 0:
            out.write("# P|net|addr|created|created_ts|discovered_ts|liq|fdv|price|dex|base|quote|m5 b,s,buyers,sellers|h1 b,s,buyers,sellers|vol_h1\n")
        a = b = due = 0
        if "--stage-b-only" not in sys.argv:
            an = arg("--alert-nets", ",".join(ALERT_NETS)).split(",")
            a = stage_a(nets, pages, seen, out, alerts="--alerts" in sys.argv, alert_nets=an)
        if "--stage-a-only" not in sys.argv:
            _, done2, pending2 = load_state()
            done |= done2
            b, due = stage_b(max_calls, done, pending2, out)
            out.flush()
            c_n = stage_c(max_calls, out)
    text = "GT COLLECT v3.0 new_pools_recorded=%d candles_done=%d due_total=%d calls=%d telegram_errors=%s" % (
        a, b, due, CALLS[0], sorted(set(TG_ERRORS))[:3])
    print(text)
    if "--stage-a-only" in sys.argv:
        if rot_n:
            with open(os.path.join(OUT, "rotation.txt"), "w") as fh:
                fh.write(str((rot_i + STATS["rotated"]) % rot_n))
        status("DISCOVER %s\nother networks scanned this run=%d of %d, alerts sent=%d, rate-limit answers (429)=%d\nnetworks with possible gaps (page limit reached, all pools new): %d %s\n%s\nrunner IP (masked): %s\nmessages waiting in the queue: %d, dropped (too old or failed 6 times): %d" % (
            text, STATS["rotated"], rot_n, STATS["alerts"], STATS["http429"], len(SAT), ",".join(SAT[:15]),
            "ESTIMATED NEW POOLS PER DAY (this run): " + ", ".join("%s=%d" % kv for kv in sorted(RATES.items(), key=lambda kv: -kv[1])[:12]),
            public_ip(), STATS.get("queued", 0), len(DROPPED)) + ("\n" + "\n".join(WARN) if WARN else ""))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as sf:
            sf.write("```\n" + text + "\n```\n")


if __name__ == "__main__":
    main()
