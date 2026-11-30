#!/usr/bin/env python3
"""
Powehi 采集器 —— 在黑暗中看见信号。

只依赖 Python 标准库。每次运行：
  1. 从 DexScreener（推广 / 新资料）和 GeckoTerminal（各链热门池）发现候选代币
  2. 统一用 DexScreener 交易对数据补全指标
  3. 规则打分（动量、买压、活跃度、流动性、多源共振、风险扣分）
  4. 归纳叙事热度，与上一轮比较
  5. 追踪历史信号的后续表现（战绩），这是项目长期积累的核心资产
  6. 写出 site/data/*.json 给网页使用，按天归档 history/*.jsonl
  7. 可选：Claude 生成中文简报、Telegram 推送高分信号

用法：
  python collector/powehi.py                # 真实运行
  python collector/powehi.py --fixtures DIR --now 2026-11-26T12:00:00Z --sample   # 离线测试
"""
import argparse
import html
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(os.getenv("POWEHI_ROOT", Path(__file__).resolve().parent.parent))
DATA = ROOT / "site" / "data"
HIST = DATA / "history"
STATE = ROOT / "state"
UA = "Mozilla/5.0 (compatible; PowehiBot/0.1; +https://powehi.xyz)"
VERSION = "0.2.0"

CHAINS = ["solana", "base", "bsc", "ethereum"]
GT_NET = {"solana": "solana", "base": "base", "bsc": "bsc", "ethereum": "eth"}

PUSH_MIN = int(os.getenv("POWEHI_PUSH_MIN") or 75)     # 达到此分数推送 Telegram
SHOW_MIN = 35                                           # 网页展示门槛
BRIEF_EVERY_H = int(os.getenv("POWEHI_BRIEF_EVERY_H") or 3)

FIXTURES = None
NOW = None


def log(msg):
    print(f"[powehi] {msg}", file=sys.stderr)


def fixture_key(url):
    return re.sub(r"[^a-zA-Z0-9]+", "_", url.split("://", 1)[-1])[:180]


def http_json(url, headers=None, data=None, timeout=20):
    if FIXTURES is not None:
        p = FIXTURES / f"{fixture_key(url)}.json"
        return json.loads(p.read_text()) if p.exists() else None
    h = {"User-Agent": UA, "Accept": "application/json"}
    h.update(headers or {})
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        h["Content-Type"] = "application/json"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=h, method="POST" if body else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(3 + attempt * 4)
                continue
            log(f"HTTP {e.code} {url[:120]}")
            return None
        except Exception as e:  # noqa: BLE001
            log(f"ERR {url[:120]}: {e}")
            time.sleep(1.5)
    return None


def pause(sec):
    if FIXTURES is None:
        time.sleep(sec)


def num(x, d=0.0):
    try:
        v = float(x)
        return v if math.isfinite(v) else d
    except (TypeError, ValueError):
        return d


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def norm(chain, addr):
    return addr if chain == "solana" else addr.lower()


def load(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:  # noqa: BLE001
        return default


def save(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    tmp.replace(path)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- 发现候选

def discover():
    cands = {}

    def add(chain, addr, src, boost=0, desc=""):
        if chain not in CHAINS or not addr:
            return
        e = cands.setdefault((chain, norm(chain, addr)), {"srcs": set(), "boost": 0, "desc": ""})
        e["srcs"].add(src)
        e["boost"] = max(e["boost"], num(boost))
        if desc and not e["desc"]:
            e["desc"] = str(desc)[:280]

    for path, tag in [("token-boosts/latest/v1", "dex_boost"),
                      ("token-boosts/top/v1", "dex_boost_top"),
                      ("token-profiles/latest/v1", "dex_profile")]:
        res = http_json(f"https://api.dexscreener.com/{path}") or []
        if isinstance(res, dict):
            res = res.get("data") or []
        for it in res:
            add(it.get("chainId"), it.get("tokenAddress"), tag,
                it.get("totalAmount") or it.get("amount") or 0, it.get("description"))
        pause(0.4)

    for chain in CHAINS:
        res = http_json(f"https://api.geckoterminal.com/api/v2/networks/{GT_NET[chain]}/trending_pools?page=1",
                        headers={"Accept": "application/json;version=20230302"}) or {}
        for d in res.get("data", []) or []:
            tid = ((((d.get("relationships") or {}).get("base_token") or {}).get("data")) or {}).get("id", "")
            if "_" in tid:
                add(chain, tid.split("_", 1)[1], "gecko_trending")
        pause(2.2)  # GeckoTerminal 免费额度约 30 次/分钟
    return cands


def fetch_pairs(chain, addrs):
    """按代币地址批量取 DexScreener 交易对，每个代币保留流动性最大的池子。"""
    best = {}
    for i in range(0, len(addrs), 30):
        batch = addrs[i:i + 30]
        res = http_json(f"https://api.dexscreener.com/tokens/v1/{chain}/{','.join(batch)}") or []
        if isinstance(res, dict):
            res = res.get("pairs") or []
        for p in res:
            a = ((p.get("baseToken") or {}).get("address")) or ""
            if not a:
                continue
            a = norm(chain, a)
            liq = num((p.get("liquidity") or {}).get("usd"))
            if a not in best or liq > num((best[a].get("liquidity") or {}).get("usd")):
                best[a] = p
        pause(0.35)
    return best


# ---------------------------------------------------------------- 标准化与打分

def build(chain, addr, p, meta):
    g = lambda *ks: _dig(p, ks)  # noqa: E731
    created = num(g("pairCreatedAt"), 0)
    info = p.get("info") or {}
    socials = len(info.get("socials") or []) + len(info.get("websites") or [])
    return {
        "id": f"{chain}:{addr}",
        "chain": chain,
        "addr": addr,
        "symbol": str(g("baseToken", "symbol") or "?")[:24],
        "name": str(g("baseToken", "name") or "")[:48],
        "url": p.get("url") or f"https://dexscreener.com/{chain}/{addr}",
        "img": info.get("imageUrl") or "",
        "dex": p.get("dexId") or "",
        "price": num(p.get("priceUsd")),
        "mcap": num(p.get("marketCap")) or num(p.get("fdv")),
        "liq": num(g("liquidity", "usd")),
        "vol_m5": num(g("volume", "m5")), "vol_h1": num(g("volume", "h1")), "vol_h24": num(g("volume", "h24")),
        "chg_m5": num(g("priceChange", "m5")), "chg_h1": num(g("priceChange", "h1")),
        "chg_h24": num(g("priceChange", "h24")),
        "buys_h1": int(num(g("txns", "h1", "buys"))), "sells_h1": int(num(g("txns", "h1", "sells"))),
        "age_h": round((NOW.timestamp() * 1000 - created) / 3.6e6, 1) if created else None,
        "socials": socials,
        "boost": meta.get("boost", 0),
        "sources": sorted(meta.get("srcs", [])),
        "desc": meta.get("desc", ""),
    }


def _dig(d, ks):
    for k in ks:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def money(v):
    if v >= 1e9:
        return f"${v / 1e9:.2f}B"
    if v >= 1e6:
        return f"${v / 1e6:.2f}M"
    if v >= 1e3:
        return f"${v / 1e3:.1f}K"
    return f"${v:.0f}"


STABLES = {"USDC", "USDT", "PYUSD", "DAI", "USDE", "FDUSD", "USD1", "TUSD", "USDS", "USDB", "FRAX", "LUSD",
           "GHO", "CRVUSD", "RLUSD", "USD0", "USDG", "EURC", "SUSDE", "USDP", "BUSD"}
MAJORS = {"SOL", "WSOL", "ETH", "WETH", "BTC", "WBTC", "CBBTC", "BNB", "WBNB", "STETH", "WSTETH", "JITOSOL",
          "MSOL", "CBETH", "TBTC", "BTCB"}
MAX_MCAP = 100e6       # Powehi 只看新兴资产，超过 1 亿美元市值不进入候选池
WASH_RATIO = 0.9       # 买单笔数占比高于此值且价格不涨，视为疑似刷单


def universe_reason(t):
    """返回排除原因；返回 None 表示进入候选池。"""
    sym = t["symbol"].upper()
    if sym in STABLES or ("USD" in sym and 0.97 <= t["price"] <= 1.03):
        return "稳定币"
    if sym in MAJORS:
        return "主流资产"
    if t["age_h"] is None:
        return "缺少上线时间（多为代币化股票或跨链资产）"
    if t["mcap"] > MAX_MCAP:
        return "市值超过 1 亿美元"
    if t["price"] <= 0:
        return "无价格"
    return None


def score(t):
    """异动分 0-100：衡量“资金和交易正在异常涌入、且交易质量可信”的程度。不是买入建议。"""
    s, why, flags = 0.0, [], []
    v1, v24, liq, mc = t["vol_h1"], t["vol_h24"], t["liq"], t["mcap"]
    tx = t["buys_h1"] + t["sells_h1"]
    br = t["buys_h1"] / tx if tx else 0.5
    chg = t["chg_h1"]
    accel = v1 / max(v24 / 24, 2_000)          # 日均基数设 2000 美元下限，防止“从零放大”
    lr = liq / mc if mc else 0
    turn = v24 / mc if mc else 0

    # 1 成交规模 0-20
    s += clamp((math.log10(max(v1, 1)) - 3.25) * 8, 0, 20)
    # 2 成交加速 0-20（成交太小不计）
    if v1 >= 10_000:
        s += clamp(math.log2(max(accel, 0.01)) * 10 + 8, 0, 20)
        if accel >= 1.8:
            why.append(f"1h 成交 {money(v1)}，是日均的 {accel:.1f} 倍")
    # 3 参与广度 0-10
    s += clamp((math.log10(max(tx, 1)) - 1.5) * 6, 0, 10)
    # 4 买压 0-15：必须有价格配合，且排除刷单形态
    wash = br > WASH_RATIO and tx > 200 and chg <= 0
    if wash:
        flags.append("买单笔数异常偏高但价格不涨，疑似刷单")
    elif chg > -5:
        s += clamp((br - 0.5) * 50, 0, 15)
        if br >= 0.6 and tx >= 50:
            why.append(f"买单占比 {br:.0%}，价格同步走强" if chg > 0 else f"买单占比 {br:.0%}")
    # 5 价格动量 0-10（温和上涨加分，过热不加）
    if 0 < chg <= 80:
        s += clamp(chg / 8, 0, 10)
    # 6 流动性健康 0-15
    s += 10 if liq >= 100_000 else 8 if liq >= 30_000 else 4 if liq >= 15_000 else 0
    if 0.05 <= lr <= 0.5:
        s += 5
    # 7 换手 0-10
    s += 10 if turn >= 0.5 else 6 if turn >= 0.2 else 3 if turn >= 0.05 else 0
    if turn >= 0.5:
        why.append(f"24h 换手 {turn:.0%}")
    # 8 多源共振 0-6
    n = len(t["sources"])
    s += min(n - 1, 2) * 3
    if n >= 2:
        why.append(f"{n} 个来源同时捕捉")
    # 9 新鲜度 0-4
    if t["age_h"] is not None and t["age_h"] <= 72:
        s += 4

    # 扣分
    if turn < 0.01:
        flags.append("换手极低，交易冷清"); s -= 10
    if mc and lr < 0.02:
        flags.append("流动性与市值失衡"); s -= 10
    if chg > 150:
        flags.append("1h 涨幅过热")
    if -40 <= chg < -20:
        flags.append("1h 下跌超过 20%"); s -= 12
    if tx > 100 and t["sells_h1"] > t["buys_h1"] * 1.5:
        flags.append("抛压偏重"); s -= 8
    if br > 0.7 and chg < -5 and tx >= 100:
        flags.append("买单笔数多但价格下跌，可能有大额卖出")
    if t["socials"] == 0:
        flags.append("无社交链接")
    if t["age_h"] is not None and t["age_h"] < 1:
        flags.append("上线不足 1 小时")

    # 硬上限：任何一项不达标，再好的形态也进不了高等级
    cap = 100
    if v1 < 2_000:
        cap = min(cap, 20); flags.append("1h 成交不足 2 千美元")
    elif v1 < 10_000:
        cap = min(cap, 40); flags.append("1h 成交不足 1 万美元")
    if tx < 50:
        cap = min(cap, 40); flags.append("1h 交易少于 50 笔")
    if liq < 10_000:
        cap = min(cap, 30); flags.append("流动性低于 1 万美元")
    if chg < -40:
        cap = min(cap, 25); flags.append("1h 急跌超过 40%")
    elif chg < -20:
        cap = min(cap, 45)
    if wash:
        cap = min(cap, 30)

    t["score"] = int(clamp(round(min(s, cap)), 0, 100))
    t["buy_ratio"] = round(br, 3)
    t["accel"] = round(accel, 2)
    t["turnover"] = round(turn, 3)
    if not why:
        why.append(f"1h 成交 {money(v1)}，{tx} 笔交易")
    t["why"] = why[:4]
    t["flags"] = list(dict.fromkeys(flags))
    t["tier"] = tier(t["score"])
    return t


def tier(sc):
    return "奇点" if sc >= 75 else "视界" if sc >= 55 else "吸积" if sc >= 35 else "噪声"


# ---------------------------------------------------------------- 叙事

NARR = {
    "AI / Agent": ["ai", "agent", "agents", "gpt", "neural", "llm", "agi", "bot", "brain", "sentient"],
    "狗系": ["dog", "doge", "shib", "inu", "pup", "puppy", "bonk", "wif"],
    "猫系": ["cat", "kitty", "meow", "popcat", "mew", "neko"],
    "青蛙 / Pepe": ["pepe", "frog", "toad"],
    "宇宙 / 科幻": ["moon", "mars", "space", "star", "galaxy", "alien", "rocket", "cosmic", "orbit", "nova"],
    "游戏": ["game", "gaming", "play", "arena", "quest", "pixel"],
    "DeFi": ["swap", "yield", "stake", "lend", "vault", "dex", "perp"],
    "RWA": ["rwa", "gold", "estate", "treasury", "bond"],
    "DePIN / 算力": ["depin", "gpu", "compute", "node", "render"],
    "名人 / 时事": ["trump", "maga", "elon", "musk", "president", "cz", "vitalik"],
}
CJK = re.compile(r"[一-鿿]")


def narratives_of(t):
    text = f"{t['name']} {t['symbol']} {t['desc']}".lower()
    words = set(re.findall(r"[a-z0-9]+", text))
    out = [k for k, kws in NARR.items() if any(w in words or (len(w) >= 4 and w in text) for w in kws)]
    if CJK.search(t["name"] + t["symbol"]):
        out.append("华语")
    return out


def narrative_heat(tokens, prev):
    agg = {}
    for t in tokens:
        for n in t["narr"]:
            a = agg.setdefault(n, {"name": n, "heat": 0.0, "count": 0, "top": []})
            a["heat"] += t["score"]
            a["count"] += 1
            a["top"].append((t["score"], t["symbol"]))
    out = []
    for a in agg.values():
        a["heat"] = round(a["heat"])
        p = prev.get(a["name"])
        a["delta"] = None if p is None or p < 40 else round((a["heat"] - p) / max(p, 1) * 100)
        a["top"] = [s for _, s in sorted(a["top"], reverse=True)[:3]]
        out.append(a)
    out.sort(key=lambda a: a["heat"], reverse=True)
    return out[:10]


# ---------------------------------------------------------------- 有效性检验（对照组）
#
# 每个进入候选池的代币，每 6 小时窗口登记一次入场价和当时的分数。
# 分数 ≥55 的是“入选组”，其余是“对照组”。1h / 6h / 24h 后读取价格，计算收益。
# 只有入选组持续跑赢对照组，信号才算有价值。结果全部公开在网站上。

HORIZONS = (("1h", 1), ("6h", 6), ("24h", 24))
WINDOW_H = 6
SEL_MIN = 55
MIN_N = 30            # 每组样本少于这个数，不下结论
EVAL_DAYS = 7
# 条目格式：[id, symbol, ts(epoch 分钟), 入场价, 分数, r1h, r6h, r24h]
# r 取值：None 待结算；数字 = 收益率；"x" 错过结算时间；"g" 取不到价格


def cohort_add(pending, tokens):
    win = int(NOW.timestamp() // (WINDOW_H * 3600))
    now_m = int(NOW.timestamp() // 60)
    for t in tokens:
        sel = t["score"] >= SEL_MIN
        key = f"{t['id']}|{win}|{int(sel)}"
        if key not in pending and t["price"] > 0:
            pending[key] = [t["id"], t["symbol"], now_m, t["price"], t["score"], None, None, None]


def cohort_resolve(pending, prices):
    """prices: 本轮已知价格 {id: price}。返回结算完成、可归档的条目。"""
    now_m = NOW.timestamp() / 60
    due = []
    for key, e in pending.items():
        el_h = (now_m - e[2]) / 60
        for i, (_, h) in enumerate(HORIZONS):
            if e[5 + i] is None and el_h >= h:
                if el_h > h + max(0.75, h * 0.25):
                    e[5 + i] = "x"
                else:
                    due.append((key, i))
    need = {}
    for key, _ in due:
        cid = pending[key][0]
        if cid not in prices:
            chain, addr = cid.split(":", 1)
            need.setdefault(chain, set()).add(addr)
    for chain, addrs in need.items():
        for a, p in fetch_pairs(chain, sorted(addrs)[:900]).items():
            prices[f"{chain}:{a}"] = num(p.get("priceUsd"))
    for key, i in due:
        e = pending[key]
        p = prices.get(e[0], 0)
        e[5 + i] = round(p / e[3] - 1, 4) if p > 0 and e[3] > 0 else "g"
    done = [k for k, e in pending.items() if all(r is not None for r in e[5:8])]
    return [pending.pop(k) for k in done]


def _stats(vals, gone):
    if not vals:
        return {"n": 0, "gone": gone, "median": None, "win": None, "mean": None}
    w = [clamp(v, -1, 3) for v in vals]  # 单个暴涨最多按 +300% 计入均值，避免被极端值带偏
    return {"n": len(vals), "gone": gone, "median": round(statistics.median(vals), 4),
            "win": round(sum(v > 0 for v in vals) / len(vals), 3), "mean": round(sum(w) / len(w), 4)}


def eval_view(entries):
    cutoff = (NOW - timedelta(days=EVAL_DAYS)).timestamp() / 60
    entries = [e for e in entries if e[2] >= cutoff]
    groups = {"top": lambda s: s >= 75, "sel": lambda s: s >= SEL_MIN, "ctrl": lambda s: s < SEL_MIN}
    out = {}
    for i, (name, _) in enumerate(HORIZONS):
        row = {}
        for g, f in groups.items():
            rs = [e[5 + i] for e in entries if f(e[4])]
            row[g] = _stats([r for r in rs if isinstance(r, (int, float))], sum(r == "g" for r in rs))
        s, c = row["sel"], row["ctrl"]
        if s["n"] < MIN_N or c["n"] < MIN_N:
            row["verdict"], row["edge"] = "样本不足", None
        else:
            edge = round(s["median"] - c["median"], 4)
            row["edge"] = edge
            row["verdict"] = ("入选组跑赢对照组" if edge > 0.005 and s["win"] >= c["win"]
                              else "入选组跑输对照组" if edge < -0.005 else "两组没有明显差异")
        out[name] = row
    log_rows = sorted((e for e in entries if e[4] >= SEL_MIN), key=lambda e: -e[2])[:80]
    return {
        "updated": iso(NOW), "days": EVAL_DAYS, "sel_min": SEL_MIN, "min_n": MIN_N, "window_h": WINDOW_H,
        "horizons": out,
        "log": [{"id": e[0], "symbol": e[1], "ts": iso(datetime.fromtimestamp(e[2] * 60, timezone.utc)),
                 "score": e[4], "r": {h: e[5 + i] for i, (h, _) in enumerate(HORIZONS)}} for e in log_rows],
    }


def load_outcomes():
    rows = []
    for d in range(EVAL_DAYS + 1):
        p = STATE / "outcomes" / f"{(NOW - timedelta(days=d)):%Y-%m-%d}.jsonl"
        if p.exists():
            rows += [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return rows


def append_outcomes(done):
    if not done:
        return
    p = STATE / "outcomes" / f"{NOW:%Y-%m-%d}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        for e in done:
            f.write(json.dumps(e, ensure_ascii=False, separators=(",", ":")) + "\n")


def pct(v):
    return "—" if v is None else f"{v * 100:+.1f}%"


# ---------------------------------------------------------------- 简报

def eval_sentence(ev):
    r = ev["horizons"]["24h"]
    if r["verdict"] == "样本不足":
        r = ev["horizons"]["6h"]
        hz = "6 小时"
    else:
        hz = "24 小时"
    s, c = r["sel"], r["ctrl"]
    if r["verdict"] == "样本不足":
        return (f"有效性检验仍在积累样本（入选组 {s['n']} 个，对照组 {c['n']} 个，每组至少需要 {MIN_N} 个），"
                "暂不下结论。")
    return (f"过去 {ev['days']} 天，入选信号 {hz}后的中位收益 {pct(s['median'])}，"
            f"对照组 {pct(c['median'])}，结论：{r['verdict']}。")


def template_brief(sig, narr, ev):
    top = [t for t in sig if t["score"] >= SEL_MIN][:3]
    parts = []
    if narr:
        parts.append(f"本轮候选池里热度最高的叙事是 {'、'.join(n['name'] for n in narr[:3])}。")
    if top:
        parts.append("达到视界级别的异动：" + "；".join(
            f"{t['symbol']}（{t['chain']}，{t['score']} 分，{'，'.join(t['why'][:2])}）" for t in top) + "。")
    else:
        parts.append("本轮没有代币达到视界级别（55 分），大多数异动成交太小或伴随下跌，不值得关注。")
    parts.append(eval_sentence(ev))
    parts.append("异动分衡量的是资金涌入和交易质量，不是买入建议。")
    return "\n\n".join(parts)


def llm_brief(sig, narr, ev):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    compact = [{k: t[k] for k in ("symbol", "chain", "score", "tier", "mcap", "liq", "vol_h1", "chg_h1",
                                  "buy_ratio", "turnover", "why", "flags", "narr")} for t in sig[:15]]
    prompt = (
        "你是 Powehi 的链上观测员。根据下面的 JSON 数据，用简体中文写 150 到 250 字的市场简报，分 2 到 3 个短段落："
        "叙事动向；最值得关注的 2 到 3 个异动及原因（同时说出它们的风险标记）；信号有效性检验的当前结论。"
        "严格只用数据里的数字，不要编造，不要给买卖建议，不要夸大。如果没有 55 分以上的代币，就如实说市场缺少高质量异动。"
        "最后一句写“异动分不是买入建议。”\n\n"
        f"异动：{json.dumps(compact, ensure_ascii=False)}\n叙事：{json.dumps(narr[:6], ensure_ascii=False)}\n"
        f"有效性检验：{json.dumps(ev['horizons'], ensure_ascii=False)}")
    res = http_json("https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                    data={"model": os.getenv("POWEHI_MODEL") or "claude-haiku-5-5", "max_tokens": 800,
                          "messages": [{"role": "user", "content": prompt}]}, timeout=60)
    try:
        return "".join(b.get("text", "") for b in res["content"]).strip() or None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- Telegram

def tg_push(tokens, pushed, ev=None):
    tok, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    fresh = [t for t in tokens if t["score"] >= PUSH_MIN and t["id"] not in pushed]
    for t in fresh[:5]:
        if tok and chat:
            e = html.escape
            text = (f"🕳 <b>{e(t['symbol'])}</b> · {e(t['chain'])} · 异动分 {t['score']}（{t['tier']}）\n"
                    f"市值 {money(t['mcap'])} · 流动性 {money(t['liq'])} · 1h 量 {money(t['vol_h1'])}\n"
                    f"1h {t['chg_h1']:+.0f}% · 买单 {t['buy_ratio']:.0%}\n"
                    + "".join(f"· {e(w)}\n" for w in t["why"])
                    + ("⚠ " + e("、".join(t["flags"])) + "\n" if t["flags"] else "")
                    + f"<a href=\"{e(t['url'])}\">图表</a> · <a href=\"https://powehi.xyz\">powehi.xyz</a>\n"
                    + ("检验：" + e(eval_sentence(ev)) + "\n" if ev else "") + "异动分不是买入建议")
            http_json(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True})
        pushed[t["id"]] = iso(NOW)
    cutoff = iso(NOW - timedelta(days=3))
    return {k: v for k, v in pushed.items() if v >= cutoff}


# ---------------------------------------------------------------- 主流程

def reset_sample():
    """首次真实运行时清掉示例数据，避免污染检验结果。"""
    marker = STATE / "SAMPLE"
    if marker.exists():
        log("检测到示例数据，正在清空 state/ 与 history/")
        for p in list(STATE.glob("*.json")) + list(STATE.glob("outcomes/*")) + list(HIST.glob("*")):
            p.unlink()
        marker.unlink()


def main(argv=None):
    global FIXTURES, NOW
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures")
    ap.add_argument("--now")
    ap.add_argument("--sample", action="store_true")
    a = ap.parse_args(argv)
    FIXTURES = Path(a.fixtures) if a.fixtures else None
    NOW = datetime.fromisoformat(a.now.replace("Z", "+00:00")) if a.now else datetime.now(timezone.utc)
    STATE.mkdir(parents=True, exist_ok=True)
    HIST.mkdir(parents=True, exist_ok=True)
    if a.sample:
        (STATE / "SAMPLE").write_text("1")
    else:
        reset_sample()
    for old in ("tracker.json",):  # v0.1 的峰值战绩已废弃：峰值无法成交，会高估信号价值
        (STATE / old).unlink(missing_ok=True)
    (DATA / "record.json").unlink(missing_ok=True)

    t0 = time.time()
    cands = discover()
    by_chain = {}
    for (c, addr) in cands:
        by_chain.setdefault(c, []).append(addr)
    scanned, excluded = [], {}
    for c, addrs in by_chain.items():
        pairs = fetch_pairs(c, addrs)
        for addr in addrs:
            p = pairs.get(addr)
            if not p:
                continue
            t = build(c, addr, p, cands[(c, addr)])
            scanned.append(t)
            why = universe_reason(t)
            if why:
                excluded[why] = excluded.get(why, 0) + 1
                continue
            score(t)
            t["narr"] = narratives_of(t)
    tokens = [t for t in scanned if "score" in t]
    tokens.sort(key=lambda t: (t["score"], t["vol_h1"]), reverse=True)
    log(f"候选 {len(cands)}，取到数据 {len(scanned)}，进入候选池 {len(tokens)}，排除 {excluded}")
    if not tokens:
        log("本轮没有拿到任何数据，保留上一轮结果")
        return 0

    prev = load(STATE / "narr_prev.json", {})
    narr = narrative_heat(tokens, prev)
    save(STATE / "narr_prev.json", {n["name"]: n["heat"] for n in narr})

    # 有效性检验：先结算到期的，再登记本轮的
    cohort = load(STATE / "cohort.json", {})
    prices = {t["id"]: t["price"] for t in scanned}
    append_outcomes(cohort_resolve(cohort, prices))
    cohort_add(cohort, tokens)
    save(STATE / "cohort.json", cohort)
    ev = eval_view(load_outcomes() + list(cohort.values()))
    save(DATA / "eval.json", ev)

    shown = [t for t in tokens if t["score"] >= SHOW_MIN][:80]
    srcs = {}
    for t in scanned:
        for s in t["sources"]:
            srcs[s] = srcs.get(s, 0) + 1
    save(DATA / "signals.json", {
        "meta": {"updated": iso(NOW), "scanned": len(scanned), "eligible": len(tokens), "shown": len(shown),
                 "selected": sum(t["score"] >= SEL_MIN for t in tokens), "excluded": excluded,
                 "sources": srcs, "chains": CHAINS, "sample": bool(a.sample), "version": VERSION,
                 "elapsed_s": round(time.time() - t0, 1)},
        "signals": shown, "narratives": narr})

    day = NOW.strftime("%Y-%m-%d")
    with open(HIST / f"{day}.jsonl", "a", encoding="utf-8") as f:
        for t in shown:
            f.write(json.dumps({"ts": iso(NOW), **{k: t[k] for k in (
                "id", "symbol", "score", "price", "mcap", "liq", "vol_h1", "chg_h1", "buy_ratio", "narr",
                "sources")}}, ensure_ascii=False) + "\n")
    save(HIST / "index.json", {"days": sorted(p.stem for p in HIST.glob("*.jsonl"))})

    st = load(STATE / "brief_state.json", {})
    slot = f"{day}-{NOW.hour // BRIEF_EVERY_H}"
    if st.get("slot") != slot or not (DATA / "brief.json").exists():
        text = llm_brief(tokens, narr, ev)
        src = "claude" if text else "template"
        text = text or template_brief(tokens, narr, ev)
        save(DATA / "brief.json", {"updated": iso(NOW), "source": src, "text": text})
        save(STATE / "brief_state.json", {"slot": slot})

    save(STATE / "pushed.json", tg_push(tokens, load(STATE / "pushed.json", {}), ev))
    log(f"完成：展示 {len(shown)}，入选 {sum(t['score'] >= SEL_MIN for t in tokens)}，"
        f"待结算 {len(cohort)}，用时 {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
