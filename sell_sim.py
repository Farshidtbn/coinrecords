#!/usr/bin/env python3
"""sell_sim.py v1 (stdlib). OWN sell simulation: buys the token with ETH and sells it all back inside ONE eth_call
(Uniswap V2 router; helper contract injected with a state override; nothing is sent to the chain).
  status 0 = round trip worked (loss = fees + tax + price impact), 1 = buy failed (no V2 route: INCONCLUSIVE),
  2 = SELL REVERTED (honeypot / sell blocked), 3 = no tokens received.
Works on the latest block (live) and on OLD blocks (needs an ARCHIVE RPC: Alchemy Free works).
Secret ALCHEMY_RPC = full https URL of any Ethereum mainnet archive endpoint (empty = keyless eth.drpc.org). Tested on a local EVM with real Uniswap V2
contracts (normal token 0.5 pct loss, 10 pct tax -> 9.7, 60 pct tax -> 57.9, honeypot -> status 2).
  python3 sell_sim.py past        -> 2024 sample at entry (+5 min) and at exit (+4 h)  -> data/safety/sellsim_2024.txt
  python3 sell_sim.py token 0x..  -> one token now
  python3 sell_sim.py check       -> tests the RPC (state override + archive)"""
import json, os, sys, time, urllib.request

ROUTER2 = "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D"
HELPER = "0x00000000000000000000000000000000000000aa"
USER = "0x00000000000000000000000000000000000000bb"
SEL = "b11449e7"
CODE = "0x608060405260043610610020575f3560e01c8063b11449e71461002b575f80fd5b3661002757005b5f80fd5b61003e6100393660046103fd565b610062565b60408051948552602085019390935291830152606082015260800160405180910390f35b6040805160028082526060820183525f92839283928392839291906020830190803683370190505090505f876001600160a01b031663ad5c46486040518163ffffffff1660e01b8152600401602060405180830381865afa1580156100c9573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906100ed9190610434565b905080825f8151811061010257610102610456565b60200260200101906001600160a01b031690816001600160a01b031681525050868260018151811061013657610136610456565b6001600160a01b03929092166020928302919091018201526040805160028082526060820183525f93919290918301908036833701905050905087815f8151811061018357610183610456565b60200260200101906001600160a01b031690816001600160a01b03168152505081816001815181106101b7576101b7610456565b6001600160a01b03928316602091820292909201015234965047908a1663b6f9de95885f87306101e842606461047e565b6040518663ffffffff1660e01b815260040161020794939291906104d9565b5f604051808303818588803b15801561021e575f80fd5b505af193505050508015610230575060015b6102485750600196505f94508493506103dd92505050565b6040516370a0823160e01b81523060048201526001600160a01b038a16906370a0823190602401602060405180830381865afa15801561028a573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906102ae919061050d565b9550855f036102cb5750600396505f94508493506103dd92505050565b60405163095ea7b360e01b81526001600160a01b038b81166004830152602482018890528a169063095ea7b3906044016020604051808303815f875af1925050508015610335575060408051601f3d908101601f1916820190925261033291810190610524565b60015b61034a5750600296505f93506103dd92505050565b50476001600160a01b038b1663791ac947885f863061036a42606461047e565b6040518663ffffffff1660e01b815260040161038a959493929190610543565b5f604051808303815f87803b1580156103a1575f80fd5b505af19250505080156103b2575060015b6103c85750600297505f94506103dd9350505050565b6103d2814761057e565b95505f985050505050505b92959194509250565b6001600160a01b03811681146103fa575f80fd5b50565b5f806040838503121561040e575f80fd5b8235610419816103e6565b91506020830135610429816103e6565b809150509250929050565b5f60208284031215610444575f80fd5b815161044f816103e6565b9392505050565b634e487b7160e01b5f52603260045260245ffd5b634e487b7160e01b5f52601160045260245ffd5b808201808211156104915761049161046a565b92915050565b5f8151808452602080850194508084015f5b838110156104ce5781516001600160a01b0316875295820195908201906001016104a9565b509495945050505050565b848152608060208201525f6104f16080830186610497565b6001600160a01b03949094166040830152506060015292915050565b5f6020828403121561051d575f80fd5b5051919050565b5f60208284031215610534575f80fd5b8151801515811461044f575f80fd5b85815284602082015260a060408201525f61056160a0830186610497565b6001600160a01b0394909416606083015250608001529392505050565b818103818111156104915761049161046a56fea26469706673582212202eadafc82435e31d260bd602521234657994c56b39b34a968ad70bd1789d4ac464736f6c63430008140033"
OUT = "data/safety/sellsim_2024.txt"
DEFAULT_RPC = "https://eth.drpc.org"      # keyless public endpoint, used when the ALCHEMY_RPC secret is empty (may be rate limited)


def rpc_url():
    return os.environ.get("ALCHEMY_RPC", "").strip() or DEFAULT_RPC


def host(url):
    return url.split("//", 1)[-1].split("/", 1)[0]   # never print the key part of an endpoint


def _w(x):
    return "%064x" % (int(x, 16) if isinstance(x, str) else x)


def roundtrip(url, token, block="latest", eth=0.05, router=ROUTER2):
    """Returns (status, loss_percent or None)."""
    wei = int(eth * 10 ** 18)
    data = "0x" + SEL + _w(router) + _w(token)
    blk = block if isinstance(block, str) else hex(int(block))
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
        {"from": USER, "to": HELPER, "data": data, "value": hex(wei), "gas": hex(8000000)}, blk,
        {HELPER: {"code": CODE}, USER: {"balance": hex(10 ** 20)}}]}
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    j = json.loads(urllib.request.urlopen(req, timeout=40).read().decode())
    if "error" in j:
        raise RuntimeError(str(j["error"])[:120])
    h = j["result"][2:]
    st, ein, got, back = [int(h[64 * i:64 * i + 64], 16) for i in range(4)]
    return st, (100.0 * (1 - back / ein) if st == 0 and ein else None)


def text(url, token):
    try:
        st, loss = roundtrip(url, token)
    except Exception as e:
        return "own sell simulation: unavailable (%s)" % type(e).__name__
    return {0: "own sell simulation: round trip loss %.1f%% (fees+tax+impact)" % (loss or 0),
            1: "own sell simulation: no Uniswap V2 route (inconclusive)",
            2: "own sell simulation: SELL REVERTED - HONEYPOT, DO NOT BUY",
            3: "own sell simulation: no tokens received"}.get(st, "own sell simulation: ?")


def check():
    """Tests the endpoint: (1) eth_call with a state override on the latest block, (2) the same on an OLD block (archive).
    Writes reports/rpc_check.txt (host only, never the key)."""
    url = rpc_url()
    pepe = "0x6982508145454Ce325dDbE47a25d4ec3d2311933"
    L = ["RPC CHECK %s UTC - endpoint host: %s%s" % (time.strftime("%Y-%m-%d %H:%M", time.gmtime()), host(url),
                                                  "  (default keyless endpoint)" if not os.environ.get("ALCHEMY_RPC", "").strip() else "")]
    ok = {}
    for name, blk in (("latest block", "latest"), ("old block 18000000 (archive)", 18000000)):
        try:
            st, loss = roundtrip(url, pepe, blk)
            ok[name] = True
            L.append("%s: OK, status=%s, loss=%s" % (name, st, "-" if loss is None else "%.1f%%" % loss))
        except Exception as e:
            ok[name] = False
            L.append("%s: FAILED - %s" % (name, str(e)[:160]))
    a, b = ok["latest block"], ok["old block 18000000 (archive)"]
    L.append("RESULT: " + ("USABLE (state override + archive work)" if a and b else
                           "NO ARCHIVE (only the latest block works)" if a else "NOT USABLE (state override not supported or endpoint refused)"))
    os.makedirs("reports", exist_ok=True)
    open("reports/rpc_check.txt", "w", encoding="utf-8").write("\n".join(L) + "\n")
    print("\n".join(L))


def past():
    import etherscan_check as ec
    import past_checks as pc
    url = rpc_url()
    os.makedirs("data/safety", exist_ok=True)
    try:                                                    # do not burn Etherscan calls on a dead endpoint
        roundtrip(url, "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "latest")
    except Exception as e:
        print("RPC not usable, skipping:", str(e)[:120])
        return
    have = set()
    if os.path.exists(OUT):                                 # rows with errors are retried next time
        have = {ln.split("|")[0] for ln in open(OUT, encoding="utf-8") if ln.strip() and "|error_" not in ln}
    with open(OUT, "a", encoding="utf-8") as fh:
        for tok, pool, ts0, kind, quote, lq in pc.sample():
            if tok in have or kind.lower() != "v2":
                continue
            row = [tok]
            try:
                for ts in (ts0 + 300, ts0 + 300 + 14400):
                    b = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=ts, closest="before"))["result"])
                    st, loss = roundtrip(url, tok, b)
                    row += [str(st), "" if loss is None else "%.1f" % loss]
            except Exception as e:
                row = [tok, "error_" + type(e).__name__]
            fh.write("|".join(row) + "\n")
            fh.flush()
            time.sleep(0.3)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "past":
        past()
        import past_checks
        past_checks.report()
    elif len(sys.argv) > 1 and sys.argv[1] == "check":
        check()
    elif len(sys.argv) > 2 and sys.argv[1] == "token":
        print(text(rpc_url(), sys.argv[2]))
    else:
        print("usage: sell_sim.py check | past | token 0x...")
