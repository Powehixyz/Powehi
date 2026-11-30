#!/usr/bin/env python3
"""
离线模拟：伪造 DexScreener / GeckoTerminal 的接口返回，连续跑多轮采集器，
用来测试整条流水线，并生成网页预览用的示例数据（会被标记为 sample）。
真实部署后第一次运行会自动清掉这些示例数据。

  python tools/simulate.py --rounds 10 --step-h 3
"""
import argparse
import random
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))
import powehi  # noqa: E402

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
NAMES = [
    ("NEKO", "Neko Agent", "AI agent that trades memes for cats"), ("ORBIT", "Orbit Pup", "a dog in orbit"),
    ("ACCR", "Accretion", "cosmic DeFi vault"), ("黑洞猫", "黑洞猫", "华语社区猫咪币"),
    ("PXQ", "Pixel Quest", "on-chain arena game"), ("RONIN", "GPU Ronin", "DePIN compute for AI"),
    ("FROGSTR", "Frogstar", "pepe from another galaxy"), ("LINU", "Lunar Inu", "moon dog"),
    ("SIGMA", "Vault Sigma", "yield vault"), ("NOVA", "Nova Brain", "sentient AI agent network"),
    ("GOLDX", "Gold Ledger", "tokenized gold RWA"), ("WIFHAT", "Hat Dog", "dog with a hat"),
    ("MEOWAI", "Meow GPT", "cat llm"), ("TOAD", "Toad King", "frog meme"), ("PERPX", "PerpX", "perp dex"),
    ("龙", "龙年", "华语 meme"), ("RCKT", "Rocket Club", "space rocket meme"), ("BONKER", "Bonker", "bonk fork"),
    ("AGNT", "Agent Zero", "autonomous agents"), ("NODE", "NodeFi", "depin node rewards"),
    ("ARENA", "Arena Kings", "pvp game"), ("ALIEN", "Alien Cat", "cat from mars"),
    ("STAKE", "Stake Club", "stake and earn"), ("PUPAI", "Pup AI", "dog agent"), ("OWL", "Night Owl", "owl"),
    ("ECLPS", "Eclipse", "a dark moon"), ("BRAIN", "Big Brain", "neural meme"), ("TREAS", "T-Bill Coin", "treasury rwa"),
    ("KITTY", "Kitty Kart", "racing game cat"), ("GALX", "Galaxy Dog", "galaxy inu"), ("DUSK", "Dusk", ""),
    ("RENDR", "Render Cat", "gpu cat"), ("ZAP", "Zap Swap", "swap"), ("BLOOP", "Bloop", ""),
    ("MARS", "Mars Pepe", "pepe on mars"), ("COSMO", "Cosmo Agent", "AI agent in space"),
]
CHAIN_W = [("solana", 0.55), ("base", 0.22), ("bsc", 0.15), ("ethereum", 0.08)]
GT_NET = {"solana": "solana", "base": "base", "bsc": "bsc", "ethereum": "eth"}


def make_tokens(rng):
    toks = []
    for sym, name, desc in NAMES:
        r, acc = rng.random(), 0
        for c, w in CHAIN_W:
            acc += w
            if r <= acc:
                break
        addr = ("".join(rng.choice(B58) for _ in range(43)) + "pump") if c == "solana" else \
            "0x" + "".join(rng.choice("0123456789abcdef") for _ in range(40))
        fate = rng.choices(["moon", "pump", "flat", "fade", "rug"], [0.07, 0.2, 0.3, 0.3, 0.13])[0]
        toks.append({"sym": sym, "name": name, "desc": desc, "chain": c, "addr": addr, "fate": fate,
                     "price": 10 ** rng.uniform(-6, -2), "supply": 1e9, "born": rng.randint(-6, 6),
                     "liq_ratio": rng.uniform(0.04, 0.3) if fate != "rug" else rng.uniform(0.008, 0.03),
                     "socials": rng.choice([0, 1, 2, 3, 3]), "mom": 0.0})
    return toks


def step(t, rng, rnd, k=1.0):
    drift = {"moon": 0.2, "pump": 0.06, "flat": 0.0, "fade": -0.09, "rug": -0.5 if rnd > t["born"] + RUG_AFTER else 0.12}
    m = drift[t["fate"]] * k + rng.gauss(0, 0.12) * k ** 0.5
    t["mom"] = m
    t["price"] *= max(0.05, 1 + m)


def pair(t, rng, now):
    mc = t["price"] * t["supply"]
    liq = mc * t["liq_ratio"]
    v24 = mc * rng.uniform(0.3, 2.5)
    heat = max(0.2, 1 + t["mom"] * 4)
    v1 = v24 / 24 * heat * rng.uniform(0.7, 1.6)
    tx = int(max(5, v1 / rng.uniform(150, 600)))
    br = min(0.88, max(0.15, 0.5 + t["mom"] * 0.6 + rng.gauss(0, 0.05)))
    soc = [{"type": "twitter", "url": "https://x.com/example"}] * t["socials"]
    return {"chainId": t["chain"], "dexId": "raydium" if t["chain"] == "solana" else "uniswap",
            "url": f"https://dexscreener.com/{t['chain']}/{t['addr']}", "pairAddress": t["addr"][::-1],
            "baseToken": {"address": t["addr"], "name": t["name"], "symbol": t["sym"]},
            "priceUsd": f"{t['price']:.10f}", "marketCap": mc, "fdv": mc,
            "liquidity": {"usd": liq}, "volume": {"m5": v1 / 12, "h1": v1, "h6": v1 * 5, "h24": v24},
            "priceChange": {"m5": t["mom"] * 10, "h1": t["mom"] * 100 * rng.uniform(0.6, 1.4),
                            "h6": t["mom"] * 180, "h24": t["mom"] * 260},
            "txns": {"h1": {"buys": int(tx * br), "sells": int(tx * (1 - br))}},
            "pairCreatedAt": int((now - timedelta(hours=rng.uniform(0.5, 60))).timestamp() * 1000),
            "info": {"imageUrl": "", "socials": soc, "websites": []}}


RUG_AFTER = 12


def run(rounds, step_h, seed):
    global RUG_AFTER
    RUG_AFTER = int(9 / step_h)
    rng = random.Random(seed)
    toks = make_tokens(rng)
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    start = end - timedelta(hours=step_h * (rounds - 1))
    fx = Path(tempfile.mkdtemp())
    (powehi.STATE / "SAMPLE").parent.mkdir(parents=True, exist_ok=True)
    (powehi.STATE / "SAMPLE").write_text("1")
    powehi.reset_sample()  # 每次模拟从干净状态开始
    for rnd in range(rounds):
        now = start + timedelta(hours=step_h * rnd)
        live = [t for t in toks if t["born"] * (3 / step_h) <= rnd]
        for t in live:
            step(t, rng, rnd, step_h / 3)
        state = {"now": now, "live": live}

        def fake(url, headers=None, data=None, timeout=20, st=state):
            lv = st["live"]
            if "token-boosts/latest" in url:
                return [{"chainId": t["chain"], "tokenAddress": t["addr"], "totalAmount": rng.choice([10, 30, 100, 500])}
                        for t in rng.sample(lv, min(len(lv), 14))]
            if "token-boosts/top" in url:
                return [{"chainId": t["chain"], "tokenAddress": t["addr"], "totalAmount": 500}
                        for t in sorted(lv, key=lambda x: -x["mom"])[:5]]
            if "token-profiles/latest" in url:
                return [{"chainId": t["chain"], "tokenAddress": t["addr"], "description": t["desc"]}
                        for t in rng.sample(lv, min(len(lv), 16))]
            if "trending_pools" in url:
                net = url.split("/networks/")[1].split("/")[0]
                hot = sorted([t for t in lv if GT_NET[t["chain"]] == net], key=lambda x: -x["mom"])[:6]
                return {"data": [{"relationships": {"base_token": {"data": {"id": f"{net}_{t['addr']}"}}}} for t in hot]}
            if "/tokens/v1/" in url:
                chain, addrs = url.split("/tokens/v1/")[1].split("/", 1)
                want = {powehi.norm(chain, a) for a in addrs.split(",")}
                return [pair(t, rng, st["now"]) for t in toks
                        if t["chain"] == chain and powehi.norm(chain, t["addr"]) in want and t["born"] * (3 / step_h) <= rnd]
            return None

        powehi.http_json = fake
        args = ["--fixtures", str(fx), "--now", now.strftime("%Y-%m-%dT%H:%M:%SZ"), "--sample"]
        code = powehi.main(args)
        if rnd % 40 == 0 or rnd == rounds - 1:
            print(f"round {rnd + 1}/{rounds} {now:%m-%d %H:%M} -> exit {code}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=200)
    ap.add_argument("--step-h", type=float, default=0.25)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    run(a.rounds, a.step_h, a.seed)
