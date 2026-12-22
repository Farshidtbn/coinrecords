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
  python3 sell_sim.py check       -> tests the RPC (state override + archive)
  python3 sell_sim.py pastv4      -> V4 pools found by our collector: sell test at entry and exit -> data/safety/sellsim_v4.txt
Uniswap V4 (native ETH quote): tested on a local EVM with the real PoolManager: normal 0.6 pct, 10 pct tax 10.5, honeypot status 2."""
import json, os, sys, time, urllib.request

ROUTER2 = "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D"
HELPER = "0x00000000000000000000000000000000000000aa"
USER = "0x00000000000000000000000000000000000000bb"
SEL = "b11449e7"
CODE = "0x608060405260043610610020575f3560e01c8063b11449e71461002b575f80fd5b3661002757005b5f80fd5b61003e6100393660046103fd565b610062565b60408051948552602085019390935291830152606082015260800160405180910390f35b6040805160028082526060820183525f92839283928392839291906020830190803683370190505090505f876001600160a01b031663ad5c46486040518163ffffffff1660e01b8152600401602060405180830381865afa1580156100c9573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906100ed9190610434565b905080825f8151811061010257610102610456565b60200260200101906001600160a01b031690816001600160a01b031681525050868260018151811061013657610136610456565b6001600160a01b03929092166020928302919091018201526040805160028082526060820183525f93919290918301908036833701905050905087815f8151811061018357610183610456565b60200260200101906001600160a01b031690816001600160a01b03168152505081816001815181106101b7576101b7610456565b6001600160a01b03928316602091820292909201015234965047908a1663b6f9de95885f87306101e842606461047e565b6040518663ffffffff1660e01b815260040161020794939291906104d9565b5f604051808303818588803b15801561021e575f80fd5b505af193505050508015610230575060015b6102485750600196505f94508493506103dd92505050565b6040516370a0823160e01b81523060048201526001600160a01b038a16906370a0823190602401602060405180830381865afa15801561028a573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906102ae919061050d565b9550855f036102cb5750600396505f94508493506103dd92505050565b60405163095ea7b360e01b81526001600160a01b038b81166004830152602482018890528a169063095ea7b3906044016020604051808303815f875af1925050508015610335575060408051601f3d908101601f1916820190925261033291810190610524565b60015b61034a5750600296505f93506103dd92505050565b50476001600160a01b038b1663791ac947885f863061036a42606461047e565b6040518663ffffffff1660e01b815260040161038a959493929190610543565b5f604051808303815f87803b1580156103a1575f80fd5b505af19250505080156103b2575060015b6103c85750600297505f94506103dd9350505050565b6103d2814761057e565b95505f985050505050505b92959194509250565b6001600160a01b03811681146103fa575f80fd5b50565b5f806040838503121561040e575f80fd5b8235610419816103e6565b91506020830135610429816103e6565b809150509250929050565b5f60208284031215610444575f80fd5b815161044f816103e6565b9392505050565b634e487b7160e01b5f52603260045260245ffd5b634e487b7160e01b5f52601160045260245ffd5b808201808211156104915761049161046a565b92915050565b5f8151808452602080850194508084015f5b838110156104ce5781516001600160a01b0316875295820195908201906001016104a9565b509495945050505050565b848152608060208201525f6104f16080830186610497565b6001600160a01b03949094166040830152506060015292915050565b5f6020828403121561051d575f80fd5b5051919050565b5f60208284031215610534575f80fd5b8151801515811461044f575f80fd5b85815284602082015260a060408201525f61056160a0830186610497565b6001600160a01b0394909416606083015250608001529392505050565b818103818111156104915761049161046a56fea26469706673582212202eadafc82435e31d260bd602521234657994c56b39b34a968ad70bd1789d4ac464736f6c63430008140033"
OUT = "data/safety/sellsim_2024.txt"
OUT4 = "data/safety/sellsim_v4.txt"
PM4 = "0x000000000004444c5dc75cB358380D2e3dE08A90"      # Uniswap V4 PoolManager (Ethereum)
HELPER4 = "0x00000000000000000000000000000000000000ab"
SEL4 = "6274c596"
CODE4 = "0x608060405260043610610036575f3560e01c80631f335af5146100415780636274c5961461007357806391dd7346146100a6575f80fd5b3661003d57005b5f80fd5b34801561004c575f80fd5b5061006061005b36600461090a565b6100d2565b6040519081526020015b60405180910390f35b610086610081366004610947565b61039a565b60408051948552602085019390935291830152606082015260800161006a565b3480156100b1575f80fd5b506100c56100c0366004610985565b610457565b60405161006a91906109f3565b5f3330146100de575f80fd5b6020830151604051632961046560e21b81526001600160a01b0391821660048201529085169063a5841194906024015f604051808303815f87803b158015610124575f80fd5b505af1158015610136573d5f803e3d5ffd5b505050602084015160405163a9059cbb60e01b81526001600160a01b03878116600483015260248201869052909116915063a9059cbb906044016020604051808303815f875af115801561018c573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906101b09190610a28565b505f846001600160a01b03166311da60b46040518163ffffffff1660e01b81526004016020604051808303815f875af11580156101ef573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906102139190610a4e565b90505f856001600160a01b031663f3cd914c8660405180606001604052805f151581526020018661024390610a79565b8152602001610267600173fffd8963efd1fc6a506488495d951d5263988d25610a93565b6001600160a01b03168152506040518363ffffffff1660e01b8152600401610290929190610af5565b6020604051808303815f875af11580156102ac573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906102d09190610a4e565b9050608081901d5f600f82900b136103175760405162461bcd60e51b81526020600482015260066024820152650dcde40cae8d60d31b604482015260640160405180910390fd5b8551604051630b0d9c0960e01b81526001600160a01b0391821660048201523060248201526001600160801b038316604482015290881690630b0d9c09906064015f604051808303815f87803b15801561036f575f80fd5b505af1158015610381573d5f803e3d5ffd5b50506001600160801b0390921698975050505050505050565b5f805f803492505f866001600160a01b03166348c894918888876040516020016103c693929190610b3f565b6040516020818303038152906040526040518263ffffffff1660e01b81526004016103f191906109f3565b5f604051808303815f875af115801561040c573d5f803e3d5ffd5b505050506040513d5f823e601f3d908101601f191682016040526104339190810190610bdf565b9050808060200190518101906104499190610c73565b919995985096509450505050565b60605f80806104688587018761090a565b9250925092505f836001600160a01b031663f3cd914c8460405180606001604052806001151581526020018661049d90610a79565b81526020016104b26401000276a46001610c9e565b6001600160a01b03168152506040518363ffffffff1660e01b81526004016104db929190610af5565b6020604051808303815f875af1925050508015610515575060408051601f3d908101601f1916820190925261051291810190610a4e565b60015b6105505760408051600160208201525f91810182905260608101919091526080016040516020818303038152906040529450505050506107ea565b9050608081901d815f600f82900b1361059c5760408051600360208201525f918101829052606081019190915260800160405160208183030381529060405296505050505050506107ea565b6001600160a01b0386166311da60b46105b484610cbd565b6001600160801b03166040518263ffffffff1660e01b815260040160206040518083038185885af11580156105eb573d5f803e3d5ffd5b50505050506040513d601f19601f820116820180604052508101906106109190610a4e565b506020850151604051630b0d9c0960e01b81526001600160a01b0391821660048201523060248201526001600160801b038316604482015290871690630b0d9c09906064015f604051808303815f87803b15801561066c575f80fd5b505af115801561067e573d5f803e3d5ffd5b5050505060208501516040516370a0823160e01b81523060048201525f916001600160a01b0316906370a0823190602401602060405180830381865afa1580156106ca573d5f803e3d5ffd5b505050506040513d601f19601f820116820180604052508101906106ee9190610a4e565b9050805f036107325760408051600360208201525f91810182905260608101919091526080015b6040516020818303038152906040529750505050505050506107ea565b604051631f335af560e01b81523090631f335af590610759908a908a908690600401610cea565b6020604051808303815f875af1925050508015610793575060408051601f3d908101601f1916820190925261079091810190610a4e565b60015b6107b65760408051600260208201529081018290525f6060820152608001610715565b604080515f602082015290810183905260608101829052608001604051602081830303815290604052985050505050505050505b92915050565b6001600160a01b0381168114610804575f80fd5b50565b634e487b7160e01b5f52604160045260245ffd5b604051601f8201601f1916810167ffffffffffffffff8111828210171561084457610844610807565b604052919050565b803562ffffff8116811461085e575f80fd5b919050565b8035600281900b811461085e575f80fd5b5f60a08284031215610884575f80fd5b60405160a0810167ffffffffffffffff811182821017156108a7576108a7610807565b60405290508082356108b8816107f0565b815260208301356108c8816107f0565b60208201526108d96040840161084c565b60408201526108ea60608401610863565b606082015260808301356108fd816107f0565b6080919091015292915050565b5f805f60e0848603121561091c575f80fd5b8335610927816107f0565b92506109368560208601610874565b9295929450505060c0919091013590565b5f8082840360c0811215610959575f80fd5b8335610964816107f0565b925060a0601f1982011215610977575f80fd5b506020830190509250929050565b5f8060208385031215610996575f80fd5b823567ffffffffffffffff8111156109ac575f80fd5b8301601f810185136109bc575f80fd5b803567ffffffffffffffff8111156109d2575f80fd5b8560208284010111156109e3575f80fd5b6020919091019590945092505050565b602081525f82518060208401528060208501604085015e5f604082850101526040601f19601f83011684010191505092915050565b5f60208284031215610a38575f80fd5b81518015158114610a47575f80fd5b9392505050565b5f60208284031215610a5e575f80fd5b5051919050565b634e487b7160e01b5f52601160045260245ffd5b5f600160ff1b8201610a8d57610a8d610a65565b505f0390565b6001600160a01b0382811682821603908111156107ea576107ea610a65565b80516001600160a01b03908116835260208083015182169084015260408083015162ffffff169084015260608083015160020b9084015260809182015116910152565b610aff8184610ab2565b8151151560a0820152602082015160c08201526040909101516001600160a01b031660e082015261012061010082018190525f9082015261014001919050565b6001600160a01b038416815260e081018335610b5a816107f0565b6001600160a01b0316602083810191909152840135610b78816107f0565b6001600160a01b031660408381019190915262ffffff90610b9a90860161084c565b166060830152610bac60608501610863565b60020b60808301526080840135610bc2816107f0565b6001600160a01b031660a083015260c09091019190915292915050565b5f60208284031215610bef575f80fd5b815167ffffffffffffffff811115610c05575f80fd5b8201601f81018413610c15575f80fd5b805167ffffffffffffffff811115610c2f57610c2f610807565b610c42601f8201601f191660200161081b565b818152856020838501011115610c56575f80fd5b8160208401602083015e5f91810160200191909152949350505050565b5f805f60608486031215610c85575f80fd5b5050815160208301516040909301519094929350919050565b6001600160a01b0381811683821601908111156107ea576107ea610a65565b5f81600f0b6f7fffffffffffffffffffffffffffffff198103610ce257610ce2610a65565b5f0392915050565b6001600160a01b038416815260e08101610d076020830185610ab2565b8260c083015294935050505056fea264697066735822122018fec2303ce430a5cd6c3b03910bd78037ec64a30135829f11f8f377dff996bc64736f6c634300081a0033"
ZERO = "0x" + "0" * 40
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


def v4_key(pool_id, created_ts):
    """PoolKey (currency0, currency1, fee, tickSpacing, hooks) from the Initialize event of the pool (needs ETHERSCAN_API_KEY)."""
    import etherscan_check as ec
    import v4_collect as v4
    blk = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=int(created_ts) - 120, closest="before"))["result"])
    il = v4.logs(v4.T_INIT, pool_id, blk, blk + 200, pages=1)
    if not il:
        return None
    t, wd = il[0]["topics"], ec.words(il[0]["data"])
    return ("0x" + t[2][-40:], "0x" + t[3][-40:], int(wd[0], 16), ec.s256(wd[1]), "0x" + wd[2][-40:])


def roundtrip_v4(url, key, block="latest", eth=0.05, pm=PM4):
    """Uniswap V4 round trip (native ETH quote only). Returns (status, loss%). status 4 = reverted (inconclusive)."""
    if key[0].lower() != ZERO:
        return 5, None                                          # quote is not native ETH: not supported yet
    data = "0x" + SEL4 + _w(pm) + _w(key[0]) + _w(key[1]) + _w(key[2]) + _w(key[3] % (1 << 256)) + _w(key[4])
    blk = block if isinstance(block, str) else hex(int(block))
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
        {"from": USER, "to": HELPER4, "data": data, "value": hex(int(eth * 10 ** 18)), "gas": hex(20000000)}, blk,
        {HELPER4: {"code": CODE4}, USER: {"balance": hex(10 ** 20)}}]}
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    j = json.loads(urllib.request.urlopen(req, timeout=40).read().decode())
    if "error" in j:
        if "revert" in str(j["error"]).lower():
            return 4, None
        raise RuntimeError(str(j["error"])[:120])
    h = j["result"][2:]
    st, ein, got, back = [int(h[64 * i:64 * i + 64], 16) for i in range(4)]
    return st, (100.0 * (1 - back / ein) if st == 0 and ein else None)


def text_v4(url, pool_id, created_ts):
    try:
        key = v4_key(pool_id, created_ts)
        if key is None:
            return "own sell simulation (V4): unavailable (pool key not found)"
        st, loss = roundtrip_v4(url, key)
    except Exception as e:
        return "own sell simulation (V4): unavailable (%s)" % type(e).__name__
    hook = " [pool has a hook]" if key[4].lower() != ZERO else ""
    return {0: "own sell simulation (V4): round trip loss %.1f%% (fees+tax+impact)%s" % (loss or 0, hook),
            1: "own sell simulation (V4): buy failed (inconclusive)",
            2: "own sell simulation (V4): SELL REVERTED - HONEYPOT, DO NOT BUY%s" % hook,
            3: "own sell simulation (V4): no tokens received",
            4: "own sell simulation (V4): reverted (inconclusive: hook or unsupported pool)%s" % hook,
            5: "own sell simulation (V4): unsupported quote currency (not native ETH)"}.get(st, "own sell simulation (V4): ?")


def pastv4(limit=30):
    """V4 pools found by our collector (age > 5 h): sell test at entry (+5 min) and exit (+4 h)."""
    url = rpc_url()
    try:
        roundtrip(url, "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "latest")
    except Exception as e:
        print("RPC not usable, skipping:", str(e)[:120])
        return
    os.makedirs("data/safety", exist_ok=True)
    have = set()
    if os.path.exists(OUT4):
        have = {ln.split("|")[0] for ln in open(OUT4, encoding="utf-8") if ln.strip() and "|error_" not in ln}
    todo = []
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and c[1] == "eth" and "v4" in c[9].lower() and c[2] not in have and len(c) > 6:
            cts = int(c[4] or 0)
            if cts and time.time() - cts > 5 * 3600 and float(c[6]) >= 5000:
                todo.append((c[2], cts))
    import etherscan_check as ec
    with open(OUT4, "a", encoding="utf-8") as fh:
        for pid, cts in todo[:limit]:
            try:
                key = v4_key(pid, cts)
                if key is None:
                    fh.write("%s|nokey\n" % pid); continue
                row = [pid, "hook" if key[4].lower() != ZERO else "nohook"]
                for ts in (cts + 300, cts + 300 + 14400):
                    b = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=ts, closest="before"))["result"])
                    st, loss = roundtrip_v4(url, key, b)
                    row += [str(st), "" if loss is None else "%.1f" % loss]
            except Exception as e:
                row = [pid, "error_" + type(e).__name__]
            fh.write("|".join(row) + "\n")
            fh.flush()
            time.sleep(0.3)


CHAINS = {   # V2-style routers (same ABI as Uniswap V2). Keyless public RPCs by default; override with ETH/BSC/BASE env vars.
    "eth": {"router": ROUTER2, "rpc": None, "env": "ALCHEMY_RPC"},
    "bsc": {"router": "0x10ED43C718714eb63d5aA57B78B54704E256024E", "rpc": "https://bsc.drpc.org", "env": "BSC_RPC"},      # PancakeSwap V2
    "base": {"router": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24", "rpc": "https://base.drpc.org", "env": "BASE_RPC"},   # Uniswap V2 on Base
}
SOLANA_RPC = "https://api.mainnet-beta.solana.com"


def chain_url(net):
    c = CHAINS[net]
    return os.environ.get(c["env"], "").strip() or c["rpc"] or rpc_url()


def text_chain(net, token, dex=""):
    """V2-style pools only (pancakeswap_v2, uniswap_v2 ...). Other pool types return an empty string (no claim)."""
    if net not in CHAINS or "v2" not in dex.lower():
        return ""
    try:
        st, loss = roundtrip(chain_url(net), token, "latest", router=CHAINS[net]["router"])
    except Exception as e:
        return "own sell simulation (%s): unavailable (%s)" % (net, type(e).__name__)
    return {0: "own sell simulation (%s V2): round trip loss %.1f%% (fees+tax+impact)" % (net, loss or 0),
            1: "own sell simulation (%s): no V2 route (inconclusive)" % net,
            2: "own sell simulation (%s V2): SELL REVERTED - HONEYPOT, DO NOT BUY" % net,
            3: "own sell simulation (%s): no tokens received" % net}.get(st, "own sell simulation: ?")


SOL_MINT = "So11111111111111111111111111111111111111112"
JUPITER = "https://lite-api.jup.ag/swap/v1/quote"          # keyless quote endpoint (availability not verified)


def solana_text(mint, price_usd=None):
    """Solana is not EVM: no buy/sell simulation. (1) mint account: freeze/mint authority, Token-2022 fee extension;
    (2) Jupiter quote of SELLING about $100 of the token for SOL: is there a route and how much does it move the price."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [mint, {"encoding": "jsonParsed"}]}
    try:
        req = urllib.request.Request(os.environ.get("SOLANA_RPC", "").strip() or SOLANA_RPC, json.dumps(body).encode(),
                                     {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        j = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
        info = ((((j.get("result") or {}).get("value") or {}).get("data") or {}).get("parsed") or {}).get("info")
        if not info:
            return "solana mint check: unavailable (no mint data)"
    except Exception as e:
        return "solana mint check: unavailable (%s)" % type(e).__name__
    mint_a, freeze_a = info.get("mintAuthority"), info.get("freezeAuthority")
    ext = [x.get("extension") for x in (info.get("extensions") or [])]
    out = "solana mint check: mint authority: %s, freeze authority: %s" % ("SET" if mint_a else "none", "SET" if freeze_a else "none")
    if freeze_a:
        out += "\nFREEZE AUTHORITY SET - the owner can freeze holders (cannot sell)"
    if "transferFeeConfig" in ext:
        out += "\nToken-2022 transfer fee extension present (tax on every transfer)"
    if price_usd and price_usd > 0 and info.get("decimals") is not None:
        raw = int(100.0 / price_usd * 10 ** int(info["decimals"]))
        try:
            url = "%s?inputMint=%s&outputMint=%s&amount=%d&slippageBps=500" % (JUPITER, mint, SOL_MINT, raw)
            q = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20).read().decode())
            if q.get("outAmount"):
                out += "\njupiter sell route for about $100: out %.4f SOL, price impact %.1f%%" % (int(q["outAmount"]) / 1e9, abs(float(q.get("priceImpactPct") or 0)) * 100)
            else:
                out += "\njupiter sell route for about $100: NO ROUTE"
        except urllib.error.HTTPError as e:
            out += "\njupiter sell route for about $100: NO ROUTE (HTTP %d)" % e.code if e.code in (400, 404) else "\njupiter sell route: unavailable (HTTP %d)" % e.code
        except Exception as e:
            out += "\njupiter sell route: unavailable (%s)" % type(e).__name__
    return out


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
    """Tests each endpoint: eth_call with a state override on the latest block and on an OLD block (archive).
    Writes reports/rpc_check.txt (host only, never the key)."""
    tests = {"eth": ("0x6982508145454Ce325dDbE47a25d4ec3d2311933", 18000000),
             "bsc": ("0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82", 30000000),
             "base": ("0x4ed4E862860beD51a9570b96d89aF5E1B0Efefed", 10000000)}
    L = ["RPC CHECK %s UTC (a call that returns any status means the state override works)" % time.strftime("%Y-%m-%d %H:%M", time.gmtime())]
    for net, (tok, old) in tests.items():
        url = chain_url(net)
        ok = {}
        for name, blk in (("latest", "latest"), ("old block %d" % old, old)):
            try:
                st, loss = roundtrip(url, tok, blk, router=CHAINS[net]["router"])
                ok[name] = True
                L.append("%s | %s | %s: OK, status=%s" % (net, host(url), name, st))
            except Exception as e:
                ok[name] = False
                L.append("%s | %s | %s: FAILED - %s" % (net, host(url), name, str(e)[:110]))
        a_, b_ = list(ok.values())
        L.append("%s RESULT: %s" % (net, "USABLE (override + archive)" if a_ and b_ else "NO ARCHIVE" if a_ else "NOT USABLE"))
    os.makedirs("reports", exist_ok=True)
    open("reports/rpc_check.txt", "w", encoding="utf-8").write("\n".join(L) + "\n")
    print("\n".join(L))


def v4_key(pool_id, created_ts):
    """PoolKey (currency0, currency1, fee, tickSpacing, hooks) from the Initialize event of the pool (needs ETHERSCAN_API_KEY)."""
    import etherscan_check as ec
    import v4_collect as v4
    blk = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=int(created_ts) - 120, closest="before"))["result"])
    il = v4.logs(v4.T_INIT, pool_id, blk, blk + 200, pages=1)
    if not il:
        return None
    t, wd = il[0]["topics"], ec.words(il[0]["data"])
    return ("0x" + t[2][-40:], "0x" + t[3][-40:], int(wd[0], 16), ec.s256(wd[1]), "0x" + wd[2][-40:])


def roundtrip_v4(url, key, block="latest", eth=0.05, pm=PM4):
    """Uniswap V4 round trip (native ETH quote only). Returns (status, loss%). status 4 = reverted (inconclusive)."""
    if key[0].lower() != ZERO:
        return 5, None                                          # quote is not native ETH: not supported yet
    data = "0x" + SEL4 + _w(pm) + _w(key[0]) + _w(key[1]) + _w(key[2]) + _w(key[3] % (1 << 256)) + _w(key[4])
    blk = block if isinstance(block, str) else hex(int(block))
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [
        {"from": USER, "to": HELPER4, "data": data, "value": hex(int(eth * 10 ** 18)), "gas": hex(20000000)}, blk,
        {HELPER4: {"code": CODE4}, USER: {"balance": hex(10 ** 20)}}]}
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    j = json.loads(urllib.request.urlopen(req, timeout=40).read().decode())
    if "error" in j:
        if "revert" in str(j["error"]).lower():
            return 4, None
        raise RuntimeError(str(j["error"])[:120])
    h = j["result"][2:]
    st, ein, got, back = [int(h[64 * i:64 * i + 64], 16) for i in range(4)]
    return st, (100.0 * (1 - back / ein) if st == 0 and ein else None)


def text_v4(url, pool_id, created_ts):
    try:
        key = v4_key(pool_id, created_ts)
        if key is None:
            return "own sell simulation (V4): unavailable (pool key not found)"
        st, loss = roundtrip_v4(url, key)
    except Exception as e:
        return "own sell simulation (V4): unavailable (%s)" % type(e).__name__
    hook = " [pool has a hook]" if key[4].lower() != ZERO else ""
    return {0: "own sell simulation (V4): round trip loss %.1f%% (fees+tax+impact)%s" % (loss or 0, hook),
            1: "own sell simulation (V4): buy failed (inconclusive)",
            2: "own sell simulation (V4): SELL REVERTED - HONEYPOT, DO NOT BUY%s" % hook,
            3: "own sell simulation (V4): no tokens received",
            4: "own sell simulation (V4): reverted (inconclusive: hook or unsupported pool)%s" % hook,
            5: "own sell simulation (V4): unsupported quote currency (not native ETH)"}.get(st, "own sell simulation (V4): ?")


def pastv4(limit=30):
    """V4 pools found by our collector (age > 5 h): sell test at entry (+5 min) and exit (+4 h)."""
    url = rpc_url()
    try:
        roundtrip(url, "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "latest")
    except Exception as e:
        print("RPC not usable, skipping:", str(e)[:120])
        return
    os.makedirs("data/safety", exist_ok=True)
    have = set()
    if os.path.exists(OUT4):
        have = {ln.split("|")[0] for ln in open(OUT4, encoding="utf-8") if ln.strip() and "|error_" not in ln}
    todo = []
    for ln in open("data/gt/pools.txt", encoding="utf-8"):
        c = ln.rstrip("\n").split("|")
        if c[0] == "P" and c[1] == "eth" and "v4" in c[9].lower() and c[2] not in have and len(c) > 6:
            cts = int(c[4] or 0)
            if cts and time.time() - cts > 5 * 3600 and float(c[6]) >= 5000:
                todo.append((c[2], cts))
    import etherscan_check as ec
    with open(OUT4, "a", encoding="utf-8") as fh:
        for pid, cts in todo[:limit]:
            try:
                key = v4_key(pid, cts)
                if key is None:
                    fh.write("%s|nokey\n" % pid); continue
                row = [pid, "hook" if key[4].lower() != ZERO else "nohook"]
                for ts in (cts + 300, cts + 300 + 14400):
                    b = int(ec.call(dict(module="block", action="getblocknobytime", timestamp=ts, closest="before"))["result"])
                    st, loss = roundtrip_v4(url, key, b)
                    row += [str(st), "" if loss is None else "%.1f" % loss]
            except Exception as e:
                row = [pid, "error_" + type(e).__name__]
            fh.write("|".join(row) + "\n")
            fh.flush()
            time.sleep(0.3)


CHAINS = {   # V2-style routers (same ABI as Uniswap V2). Keyless public RPCs by default; override with ETH/BSC/BASE env vars.
    "eth": {"router": ROUTER2, "rpc": None, "env": "ALCHEMY_RPC"},
    "bsc": {"router": "0x10ED43C718714eb63d5aA57B78B54704E256024E", "rpc": "https://bsc.drpc.org", "env": "BSC_RPC"},      # PancakeSwap V2
    "base": {"router": "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24", "rpc": "https://base.drpc.org", "env": "BASE_RPC"},   # Uniswap V2 on Base
}
SOLANA_RPC = "https://api.mainnet-beta.solana.com"


def chain_url(net):
    c = CHAINS[net]
    return os.environ.get(c["env"], "").strip() or c["rpc"] or rpc_url()


def text_chain(net, token, dex=""):
    """V2-style pools only (pancakeswap_v2, uniswap_v2 ...). Other pool types return an empty string (no claim)."""
    if net not in CHAINS or "v2" not in dex.lower():
        return ""
    try:
        st, loss = roundtrip(chain_url(net), token, "latest", router=CHAINS[net]["router"])
    except Exception as e:
        return "own sell simulation (%s): unavailable (%s)" % (net, type(e).__name__)
    return {0: "own sell simulation (%s V2): round trip loss %.1f%% (fees+tax+impact)" % (net, loss or 0),
            1: "own sell simulation (%s): no V2 route (inconclusive)" % net,
            2: "own sell simulation (%s V2): SELL REVERTED - HONEYPOT, DO NOT BUY" % net,
            3: "own sell simulation (%s): no tokens received" % net}.get(st, "own sell simulation: ?")


def solana_text(mint):
    """Solana is not EVM: no buy/sell simulation here. Reads the mint account: freeze/mint authority and Token-2022 fee extension."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [mint, {"encoding": "jsonParsed"}]}
    try:
        req = urllib.request.Request(os.environ.get("SOLANA_RPC", "").strip() or SOLANA_RPC, json.dumps(body).encode(),
                                     {"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        j = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
        info = ((((j.get("result") or {}).get("value") or {}).get("data") or {}).get("parsed") or {}).get("info")
        if not info:
            return "solana mint check: unavailable (no mint data)"
    except Exception as e:
        return "solana mint check: unavailable (%s)" % type(e).__name__
    mint_a, freeze_a = info.get("mintAuthority"), info.get("freezeAuthority")
    ext = [x.get("extension") for x in (info.get("extensions") or [])]
    out = "solana mint check: mint authority: %s, freeze authority: %s" % ("SET" if mint_a else "none", "SET" if freeze_a else "none")
    if freeze_a:
        out += "\nFREEZE AUTHORITY SET - the owner can freeze holders (cannot sell)"
    if "transferFeeConfig" in ext:
        out += "\nToken-2022 transfer fee extension present (tax on every transfer)"
    return out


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
    elif len(sys.argv) > 1 and sys.argv[1] == "pastv4":
        pastv4()
        import past_checks
        past_checks.report()
    elif len(sys.argv) > 1 and sys.argv[1] == "check":
        check()
    elif len(sys.argv) > 2 and sys.argv[1] == "token":
        print(text(rpc_url(), sys.argv[2]))
    else:
        print("usage: sell_sim.py check | past | pastv4 | token 0x...")
