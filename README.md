# Powehi · 在黑暗中看见信号

powehi.xyz 的完整代码：一个**全自动运行**的链上情报站。

- 每 15 分钟扫描 Solana、Base、BSC、Ethereum 的新币与热门池
- 先过滤：稳定币、主流币、代币化股票、市值超 1 亿美元的不参与评分
- 异动分（九项指标 + 硬门槛 + 风险标记），分为 奇点（≥75）/ 视界（≥55）/ 吸积（≥35）
- 叙事热度：按主题归类并和上一轮对比
- **有效性检验**：入选组（≥55 分）与对照组 1h / 6h / 24h 收益公开对比，样本不够不下结论
- 每天归档一份数据集（`site/data/history/*.jsonl` 和 `state/outcomes/*.jsonl`），越跑越值钱
- 可选：Claude 每 3 小时写中文简报；高分信号推送到 Telegram

不需要服务器、不需要数据库，GitHub Actions 负责定时运行，GitHub Pages 负责托管，公开仓库完全免费。

## 目录

```
collector/powehi.py        采集器（只用 Python 标准库）
site/index.html            网站（单文件，黑洞动画 + 信号流 + 叙事 + 战绩 + 简报）
site/data/                 采集器写出的 JSON，网站直接读取
site/data/history/         按天归档的信号数据集
state/                     追踪战绩、去重推送等内部状态
tools/simulate.py          离线模拟器：伪造接口数据，测试整条流水线
.github/workflows/collect.yml   每 15 分钟运行 + 自动部署
```

## 10 分钟上线

1. **建仓库**：在 GitHub 新建一个**公开**仓库（例如 `powehi`），把这个文件夹全部推上去。
   私有仓库每月只有 2000 分钟免费额度，每 15 分钟跑一次会超；私有的话把 cron 改成 `*/30` 或 `0 * * * *`。
2. **开 Pages**：仓库 Settings → Pages → Source 选 **GitHub Actions**。
3. **允许写入**：Settings → Actions → General → Workflow permissions 选 **Read and write**。
4. **手动跑第一次**：Actions → powehi-collect → Run workflow。第一次真实运行会自动清掉示例数据。
5. **绑定域名**：Settings → Pages → Custom domain 填 `powehi.xyz`；在域名服务商处加记录：
   - `A` 记录 `@` → `185.199.108.153`、`185.199.109.153`、`185.199.110.153`、`185.199.111.153`
   - `CNAME` 记录 `www` → `你的用户名.github.io`
   然后勾选 Enforce HTTPS。（`site/CNAME` 已写好 powehi.xyz）
6. **powehi.ai / powehi.si**：在域名服务商处设置 301 跳转到 `https://powehi.xyz`。

## 可选配置（Settings → Secrets and variables → Actions）

| 名称 | 类型 | 作用 |
|---|---|---|
| `ANTHROPIC_API_KEY` | Secret | 填了就用 Claude 写简报，不填用规则模板 |
| `POWEHI_MODEL` | Variable | 简报模型，默认 `claude-haiku-5-5`（便宜够用） |
| `TG_BOT_TOKEN` | Secret | Telegram 机器人 token（找 @BotFather 创建） |
| `TG_CHAT_ID` | Secret | 频道写 `@你的频道名`，并把机器人设为频道管理员 |
| `POWEHI_PUSH_MIN` | Variable | 推送门槛，默认 75（建议先保持 75，检验结果出来后再调） |

开了 Telegram 后，把 `site/index.html` 顶部的 `CONFIG.tg` 改成频道链接，首页会出现订阅按钮。

成本参考：简报每 3 小时调用一次，一个月约 240 次，用 Haiku 模型通常只要几美元。

## 本地运行

```bash
python collector/powehi.py                      # 真实采集（需要能访问外网）
python tools/simulate.py                        # 离线模拟 50 小时，生成示例数据（标记为 sample）
cd site && python -m http.server 8000           # 打开 http://localhost:8000
```

## 异动分（collector/powehi.py 的 score 函数）

异动分衡量“资金正在涌入，而且交易质量可信”的程度，**不是买入建议**。

| 维度 | 满分 | 规则 |
|---|---|---|
| 成交规模 | 20 | 1h 成交额（对数），1 万美元约 6 分，10 万约 14 分 |
| 成交加速 | 20 | 1h 成交 ÷ 日均（日均下限按 2000 美元算）；1h 成交不足 1 万不计 |
| 参与广度 | 10 | 1h 交易笔数 |
| 买压 | 15 | 买单笔数占比；价格 1h 跌超 5% 不计；疑似刷单不计 |
| 价格动量 | 10 | 1h 温和上涨（0 到 80%） |
| 流动性 | 15 | 池子深度 + 流动性/市值在 5%–50% |
| 换手 | 10 | 24h 成交 ÷ 市值 |
| 多源共振 | 6 | 被几个数据源同时捕捉 |
| 新鲜度 | 4 | 上线 72 小时内 |

**硬上限**（任何一条命中，分数被封顶）：1h 成交 < 2 千美元 → 20；< 1 万美元或交易 < 50 笔 → 40；
流动性 < 1 万 → 30；1h 跌超 40% → 25；跌超 20% → 45；疑似刷单（买单笔数 > 90% 且价格不涨）→ 30。

`tests/test_scoring.py` 用 2026-11-30 的真实线上快照做回归测试，每次改规则都要跑：

```bash
python tests/test_scoring.py -v     # 打分回归
python tests/test_eval.py           # 检验逻辑单元测试
```

## 有效性检验（怎么证明信号有用）

- 候选池里的每个代币，每 6 小时登记一次价格和当时的分数
- ≥55 分是入选组，其余是对照组；1h / 6h / 24h 后结算收益
- 每组少于 30 个样本时不下结论；中位收益差 > 0.5 个百分点且胜率不低于对照组，才算“跑赢”
- 错过结算时间的样本记为“错过”，取不到价格的记为“无价格”，都不计入收益，单独公开计数
- 收益未扣除滑点、手续费和税，实际交易会更差

**调参原则：只用检验结果调参，不凭感觉。** 如果入选组持续跑输对照组，就说明规则错了，网站会如实显示。

## 数据存储

每 15 分钟的运行状态保存在 GitHub Actions 缓存里，每天提交一次快照到仓库（手动运行时也会提交）。
这样仓库一年也只增加几百个小提交，不会被撑爆。

> 所有内容为链上数据观测，不构成投资建议。
