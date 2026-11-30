"""有效性检验逻辑的单元测试。python tests/test_eval.py"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "collector"))
import powehi as P  # noqa: E402

ok = True
def check(name, cond):
    global ok
    ok &= bool(cond)
    print(("✓ " if cond else "✗ ") + name)

P.fetch_pairs = lambda chain, addrs: {}          # 离线：取不到的价格视为 "g"
t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
P.NOW = t0
pend = {}
P.cohort_add(pend, [{"id": "solana:A", "symbol": "A", "price": 1.0, "score": 80},
                    {"id": "solana:B", "symbol": "B", "price": 2.0, "score": 20},
                    {"id": "solana:C", "symbol": "C", "price": 1.0, "score": 60}])
P.cohort_add(pend, [{"id": "solana:A", "symbol": "A", "price": 9.0, "score": 80}])
check("同一窗口不重复登记", len(pend) == 3)

P.NOW = t0 + timedelta(minutes=70)
P.cohort_resolve(pend, {"solana:A": 1.5, "solana:B": 1.0})
ea, eb, ec = (pend[k] for k in sorted(pend))
check("1h 收益按入场价计算 (A +50%)", ea[5] == 0.5)
check("1h 下跌正确 (B -50%)", eb[5] == -0.5)
check("取不到价格记为 g", ec[5] == "g")

P.NOW = t0 + timedelta(hours=8)       # 6h 结算窗口是 6h~7.5h，8h 已错过
P.cohort_resolve(pend, {"solana:A": 3.0})
check("错过结算时间记为 x，不硬算", ea[6] == "x")

P.NOW = t0 + timedelta(hours=24, minutes=10)
done = P.cohort_resolve(pend, {"solana:A": 0.5, "solana:B": 4.0, "solana:C": 1.0})
check("24h 结算后条目归档", len(done) == 3 and not pend)

ev = P.eval_view(done)
check("样本不足时不下结论", ev["horizons"]["24h"]["verdict"] == "样本不足")

# 构造足够样本：入选组中位 +10%，对照组中位 -5%
P.NOW = t0
rows = [["x:%d" % i, "S", int(t0.timestamp() // 60), 1, 70, 0.1, 0.1, 0.1] for i in range(40)]
rows += [["y:%d" % i, "T", int(t0.timestamp() // 60), 1, 30, -0.05, -0.05, -0.05] for i in range(40)]
ev = P.eval_view(rows)
check("入选组跑赢时给出正确结论", ev["horizons"]["24h"]["verdict"] == "入选组跑赢对照组")
rows2 = [r[:5] + [-0.2, -0.2, -0.2] if r[4] == 70 else r for r in rows]
check("入选组跑输时如实给出", P.eval_view(rows2)["horizons"]["24h"]["verdict"] == "入选组跑输对照组")
big = rows + [["z", "Z", rows[0][2], 1, 70, 50.0, 50.0, 50.0]]
check("极端暴涨在均值里被封顶为 +300%", P.eval_view(big)["horizons"]["24h"]["sel"]["mean"] < 0.2)
check("超过 7 天的样本不计入", P.eval_view([["o", "O", int((t0 - timedelta(days=8)).timestamp() // 60), 1, 70, 1, 1, 1]])["horizons"]["1h"]["sel"]["n"] == 0)
sys.exit(0 if ok else 1)
