"""打分回归测试：用 2026-11-30 线上真实快照检查规则是否合理。python tests/test_scoring.py"""
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))
import powehi  # noqa: E402

def rows():
    for r in csv.DictReader(open(Path(__file__).with_name("real_snapshot_2026-11-30.csv"))):
        f = lambda k: float(r[k])  # noqa: E731
        yield r, {"symbol": r["symbol"], "name": r["symbol"], "chain": r["chain"], "price": 0.5,
                  "mcap": f("mcap"), "liq": f("liq"), "vol_h1": f("vol_h1"), "vol_h24": f("vol_h24"),
                  "buys_h1": int(f("buys_h1")), "sells_h1": int(f("sells_h1")),
                  "age_h": None if r["age_h"] == "null" else f("age_h"), "chg_h1": f("chg_h1"),
                  "socials": int(r["socials"]), "sources": ["s"] * int(r["nsrc"]), "desc": ""}

out = {}
for r, t in rows():
    ex = powehi.universe_reason(t)
    if ex:
        out[t["symbol"]] = ("排除", ex, int(r["old"]))
        continue
    powehi.score(t)
    out[t["symbol"]] = (t["score"], t["tier"], int(r["old"]), t["why"], t["flags"])

if "-v" in sys.argv:
    for k, v in sorted(out.items(), key=lambda kv: -kv[1][0] if isinstance(kv[1][0], int) else 999):
        print(k, v)

S = lambda k: out[k][0]  # noqa: E731
checks = {
    "稳定币被排除": out["PYUSD"][0] == "排除",
    "代币化股票（无上线时间）被排除": all(out[k][0] == "排除" for k in ("NVDAc", "SNDKc", "GOOGLc")),
    "超大市值被排除": all(out[k][0] == "排除" for k in ("VVV", "ABR", "ARK")),
    "成交冷清的老币 DRB 不再高分": S("DRB") <= 20,
    "1h 成交 159 美元的 KTA ≤20": S("KTA") <= 20,
    "1h 跌 37% 的 Coin 不进视界": S("Coin") < 55,
    "1h 跌 75% 的 Peepleware ≤25": S("Peepleware") <= 25,
    "疑似刷单的 MOODENG ≤30": S("MOODENG") <= 30,
    "成交不足 1 万的 zc 不超过 40": S("zc") <= 40,
    "温和上涨且换手高的 Fortnite2 进视界": S("Fortnite2") >= 55,
}
bad = [k for k, ok in checks.items() if not ok]
for k, ok in checks.items():
    print(("✓ " if ok else "✗ ") + k)
sys.exit(1 if bad else 0)
