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
VERSION = "0.1.0"

CHAINS = ["solana", "base", "bsc", "ethereum"]
GT_NET = {"solana": "solana", "base": "base", "bsc": "bsc", "ethereum": "eth"}

TRACK_MIN = int(os.getenv("POWEHI_TRACK_MIN", "55"))   # 达到此分数开始追踪战绩
PUSH_MIN = int(os.getenv("POWEHI_PUSH_MIN", "75"))     # 达到此分数推送 Telegram
SHOW_MIN = 35                                           # 网页展示门槛
TRACK_DAYS = 7
BRIEF_EVERY_H = int(os.getenv("POWEHI_BRIEF_EVERY_H", "3"))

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


def score(t):
    s, why, flags = 0.0, [], []
    base = max(t["vol_h24"] / 24, 1)
    accel = t["vol_h1"] / base
    s += clamp(math.log2(max(accel, 0.01)) * 12 + 12, 0, 25)
    if accel >= 1.8:
        why.append(f"1h 成交量是日均的 {accel:.1f} 倍")

    tx = t["buys_h1"] + t["sells_h1"]
    br = t["buys_h1"] / tx if tx else 0.5
    s += clamp((br - 0.45) * 80, 0, 20)
    if br >= 0.6 and tx >= 30:
        why.append(f"买单占比 {br:.0%}")
    s += clamp(math.log10(max(tx, 1)) * 5.5, 0, 15)

    liq, mc = t["liq"], t["mcap"]
    s += 12 if liq >= 50_000 else 7 if liq >= 20_000 else 3 if liq >= 10_000 else 0
    lr = liq / mc if mc else 0
    if 0.05 <= lr <= 0.6:
        s += 8
    n = len(t["sources"])
    s += min(n - 1, 2) * 6
    if n >= 2:
        why.append(f"{n} 个来源同时捕捉")
    if t["socials"] >= 2:
        s += 4
    if 0 < t["chg_h1"] < 150:
        s += 4
    if liq >= 50_000:
        why.append(f"流动性 {money(liq)}")

    if liq < 10_000:
        flags.append("流动性极低"); s -= 15
    if mc and lr < 0.02:
        flags.append("流动性与市值失衡"); s -= 10
    if t["chg_h1"] > 300:
        flags.append("1h 涨幅过热"); s -= 8
    if t["chg_h1"] < -40:
        flags.append("1h 急跌"); s -= 10
    if br < 0.35 and tx > 50:
        flags.append("抛压偏重"); s -= 8
    if t["age_h"] is not None and t["age_h"] < 1:
        flags.append("上线不足 1 小时")
    if t["socials"] == 0:
        flags.append("无社交链接")

    # 硬上限：流动性或成交太薄时，再好的形态也不进入高等级
    if liq < 2_000 or t["vol_h24"] < 2_000:
        s = min(s, 20)
    elif liq < 10_000 or t["vol_h24"] < 10_000:
        s = min(s, 40)
    t["score"] = int(clamp(round(s), 0, 100))
    t["buy_ratio"] = round(br, 3)
    t["accel"] = round(accel, 2)
    t["why"] = why[:4]
    t["flags"] = flags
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


# ---------------------------------------------------------------- 战绩追踪

def update_tracker(tracker, tokens):
    now_s = iso(NOW)
    by_id = {t["id"]: t for t in tokens}
    for t in tokens:
        if t["score"] >= TRACK_MIN and t["id"] not in tracker and t["price"] > 0:
            tracker[t["id"]] = {"id": t["id"], "chain": t["chain"], "addr": t["addr"], "symbol": t["symbol"],
                                "url": t["url"], "first_ts": now_s, "first_price": t["price"],
                                "first_score": t["score"], "tier": t["tier"], "peak_price": t["price"],
                                "last_price": t["price"], "last_ts": now_s, "mcap0": t["mcap"]}
    cutoff = NOW - timedelta(days=TRACK_DAYS)
    stale = {}
    for k, r in tracker.items():
        if k in by_id:
            _bump(r, by_id[k]["price"], now_s)
        elif datetime.fromisoformat(r["first_ts"].replace("Z", "+00:00")) >= cutoff:
            stale.setdefault(r["chain"], []).append(r["addr"])
    for chain, addrs in stale.items():
        pairs = fetch_pairs(chain, addrs[:150])
        for a, p in pairs.items():
            r = tracker.get(f"{chain}:{a}")
            if r:
                _bump(r, num(p.get("priceUsd")), now_s)
    # 超过 30 天的记录移出活跃追踪（已写入 history 归档）
    old = NOW - timedelta(days=30)
    for k in [k for k, r in tracker.items() if datetime.fromisoformat(r["first_ts"].replace("Z", "+00:00")) < old]:
        tracker.pop(k)
    return tracker


def _bump(r, price, ts):
    if price > 0:
        r["last_price"] = price
        r["last_ts"] = ts
        r["peak_price"] = max(r["peak_price"], price)


def record_view(tracker):
    cutoff = NOW - timedelta(days=TRACK_DAYS)
    rows = []
    for r in tracker.values():
        if datetime.fromisoformat(r["first_ts"].replace("Z", "+00:00")) < cutoff:
            continue
        fp = r["first_price"] or 1e-18
        rows.append({"symbol": r["symbol"], "chain": r["chain"], "url": r["url"], "tier": r["tier"],
                     "score": r["first_score"], "ts": r["first_ts"],
                     "peak_x": round(r["peak_price"] / fp, 2), "now_x": round(r["last_price"] / fp, 2)})
    rows.sort(key=lambda x: x["ts"], reverse=True)
    peaks = [x["peak_x"] for x in rows]
    stats = {
        "n": len(rows),
        "hit_2x": round(sum(p >= 2 for p in peaks) / len(peaks), 3) if peaks else None,
        "hit_1_5x": round(sum(p >= 1.5 for p in peaks) / len(peaks), 3) if peaks else None,
        "median_peak": round(statistics.median(peaks), 2) if peaks else None,
        "best": max(rows, key=lambda x: x["peak_x"]) if rows else None,
        "window_days": TRACK_DAYS,
    }
    return {"updated": iso(NOW), "stats": stats, "rows": rows[:120]}


# ---------------------------------------------------------------- 简报

def template_brief(sig, narr, rec):
    top = [t for t in sig if t["score"] >= 55][:3]
    parts = []
    if narr:
        hot = "、".join(n["name"] for n in narr[:3])
        parts.append(f"当前最热的叙事是 {hot}。")
        rising = [n for n in narr if (n["delta"] or 0) >= 25]
        if rising:
            parts.append("升温最快：" + "、".join(f"{n['name']}（+{n['delta']}%）" for n in rising[:2]) + "。")
    if top:
        parts.append("值得关注的信号：" + "；".join(
            f"{t['symbol']}（{t['chain']}，{t['score']} 分，{'，'.join(t['why'][:2]) or '多项指标同时走强'}）" for t in top) + "。")
    else:
        parts.append("本轮没有达到“视界”级别的信号，市场处于观望期。")
    st = rec["stats"]
    if st["n"]:
        parts.append(f"过去 {st['window_days']} 天共追踪 {st['n']} 个信号，"
                     f"{st['hit_2x']:.0%} 曾在采样中触及 2 倍，峰值中位数 {st['median_peak']} 倍。")
    parts.append("以上为数据观测，不构成投资建议。")
    return "\n\n".join(parts)


def llm_brief(sig, narr, rec):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key:
        return None
    compact = [{k: t[k] for k in ("symbol", "chain", "score", "tier", "mcap", "liq", "vol_h1", "chg_h1",
                                  "buy_ratio", "why", "flags", "narr")} for t in sig[:15]]
    prompt = (
        "你是 Powehi 的链上观测员。根据下面的 JSON 数据，用简体中文写一段 150 到 250 字的市场简报，"
        "分 2 到 3 个短段落：叙事动向、最值得关注的 2 到 3 个信号及原因、风险提醒。"
        "只依据数据，不编造数字，不给买卖建议，最后一句写“以上为数据观测，不构成投资建议。”\n\n"
        f"信号：{json.dumps(compact, ensure_ascii=False)}\n叙事：{json.dumps(narr[:6], ensure_ascii=False)}\n"
        f"战绩：{json.dumps(rec['stats'], ensure_ascii=False)}")
    res = http_json("https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                    data={"model": os.getenv("POWEHI_MODEL", "claude-haiku-5-5"), "max_tokens": 800,
                          "messages": [{"role": "user", "content": prompt}]}, timeout=60)
    try:
        return "".join(b.get("text", "") for b in res["content"]).strip() or None
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------- Telegram

def tg_push(tokens, pushed):
    tok, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    fresh = [t for t in tokens if t["score"] >= PUSH_MIN and t["id"] not in pushed]
    for t in fresh[:5]:
        if tok and chat:
            e = html.escape
            text = (f"🕳 <b>{e(t['symbol'])}</b> · {e(t['chain'])} · {t['tier']} {t['score']}\n"
                    f"市值 {money(t['mcap'])} · 流动性 {money(t['liq'])} · 1h 量 {money(t['vol_h1'])}\n"
                    f"1h {t['chg_h1']:+.0f}% · 买单 {t['buy_ratio']:.0%}\n"
                    + "".join(f"· {e(w)}\n" for w in t["why"])
                    + ("⚠ " + e("、".join(t["flags"])) + "\n" if t["flags"] else "")
                    + f"<a href=\"{e(t['url'])}\">图表</a> · <a href=\"https://powehi.xyz\">powehi.xyz</a>\n"
                    "数据观测，非投资建议")
            http_json(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True})
        pushed[t["id"]] = iso(NOW)
    cutoff = iso(NOW - timedelta(days=3))
    return {k: v for k, v in pushed.items() if v >= cutoff}


# ---------------------------------------------------------------- 主流程

def reset_sample():
    """首次真实运行时清掉示例数据，避免污染战绩。"""
    marker = STATE / "SAMPLE"
    if marker.exists():
        log("检测到示例数据，正在清空 state/ 与 history/")
        for p in list(STATE.glob("*.json")) + list(HIST.glob("*")):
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

    t0 = time.time()
    cands = discover()
    log(f"候选 {len(cands)} 个")
    by_chain = {}
    for (c, addr) in cands:
        by_chain.setdefault(c, []).append(addr)
    tokens = []
    for c, addrs in by_chain.items():
        pairs = fetch_pairs(c, addrs)
        for addr in addrs:
            p = pairs.get(addr)
            if p:
                t = score(build(c, addr, p, cands[(c, addr)]))
                t["narr"] = narratives_of(t)
                tokens.append(t)
    tokens.sort(key=lambda t: (t["score"], t["vol_h1"]), reverse=True)
    if not tokens:
        log("本轮没有拿到任何数据，保留上一轮结果")
        return 0

    prev = load(STATE / "narr_prev.json", {})
    narr = narrative_heat(tokens, prev)
    save(STATE / "narr_prev.json", {n["name"]: n["heat"] for n in narr})

    tracker = update_tracker(load(STATE / "tracker.json", {}), tokens)
    save(STATE / "tracker.json", tracker)
    rec = record_view(tracker)
    save(DATA / "record.json", rec)

    shown = [t for t in tokens if t["score"] >= SHOW_MIN][:80]
    srcs = {}
    for t in tokens:
        for s in t["sources"]:
            srcs[s] = srcs.get(s, 0) + 1
    save(DATA / "signals.json", {
        "meta": {"updated": iso(NOW), "scanned": len(tokens), "shown": len(shown), "sources": srcs,
                 "chains": CHAINS, "sample": bool(a.sample), "version": VERSION,
                 "elapsed_s": round(time.time() - t0, 1)},
        "signals": shown, "narratives": narr})

    # 按天归档：长期积累的数据集
    day = NOW.strftime("%Y-%m-%d")
    with open(HIST / f"{day}.jsonl", "a", encoding="utf-8") as f:
        for t in shown:
            f.write(json.dumps({"ts": iso(NOW), **{k: t[k] for k in (
                "id", "symbol", "score", "price", "mcap", "liq", "vol_h1", "chg_h1", "buy_ratio", "narr",
                "sources")}}, ensure_ascii=False) + "\n")
    days = sorted(p.stem for p in HIST.glob("*.jsonl"))
    save(HIST / "index.json", {"days": days})

    # 简报：每 BRIEF_EVERY_H 小时更新一次（控制模型调用成本）
    st = load(STATE / "brief_state.json", {})
    slot = f"{day}-{NOW.hour // BRIEF_EVERY_H}"
    if st.get("slot") != slot or not (DATA / "brief.json").exists():
        text = llm_brief(tokens, narr, rec)
        src = "claude" if text else "template"
        text = text or template_brief(tokens, narr, rec)
        save(DATA / "brief.json", {"updated": iso(NOW), "source": src, "text": text})
        save(STATE / "brief_state.json", {"slot": slot})

    save(STATE / "pushed.json", tg_push(tokens, load(STATE / "pushed.json", {})))
    log(f"完成：扫描 {len(tokens)}，展示 {len(shown)}，追踪 {len(tracker)}，用时 {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
