# Powehi · 在黑暗中看见信号

powehi.xyz 的完整代码：一个**全自动运行**的链上情报站。

- 每 15 分钟扫描 Solana、Base、BSC、Ethereum 的新币与热门池
- 七项指标打分 + 风险扣分，分为 奇点（≥75）/ 视界（≥55）/ 吸积（≥35）
- 叙事热度：按主题归类并和上一轮对比
- **公开战绩**：分数 ≥55 的信号自动登记入场价，之后持续追踪最高倍数和现价
- 每天归档一份数据集（`site/data/history/*.jsonl`），越跑越值钱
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
| `POWEHI_PUSH_MIN` | Variable | 推送门槛，默认 75 |

开了 Telegram 后，把 `site/index.html` 顶部的 `CONFIG.tg` 改成频道链接，首页会出现订阅按钮。

成本参考：简报每 3 小时调用一次，一个月约 240 次，用 Haiku 模型通常只要几美元。

## 本地运行

```bash
python collector/powehi.py                      # 真实采集（需要能访问外网）
python tools/simulate.py --rounds 12            # 离线模拟，生成示例数据
cd site && python -m http.server 8000           # 打开 http://localhost:8000
```

## 打分逻辑（collector/powehi.py 的 score 函数）

| 维度 | 满分 | 含义 |
|---|---|---|
| 成交加速 | 25 | 近 1 小时成交量 ÷ 24 小时日均 |
| 买压 | 20 | 1 小时买单笔数占比 |
| 活跃度 | 15 | 1 小时交易笔数（对数） |
| 流动性 | 12 | 5 万美元以上满分 |
| 健康度 | 8 | 流动性 / 市值在 5%–60% 之间 |
| 多源共振 | 12 | 被几个数据源同时捕捉 |
| 社交 + 温和上涨 | 8 | 有社交链接；1h 涨幅为正但不过热 |

风险扣分：流动性 < 1 万、流动性/市值失衡、1h 暴涨 >300%、1h 急跌、抛压重。
硬上限：流动性或日成交 < 1 万美元的代币最高 40 分，< 2 千最高 20 分。

**调参是这个项目最重要的长期工作。** 战绩表就是你的反馈：哪类信号后来真的涨了，就提高相应维度的权重。

## 数据会越积越多

每次运行都会提交一次数据。几个月后仓库会变大，到第 2 阶段可以把 history 搬到 Cloudflare R2 或 Supabase，详见 ROADMAP.md。

> 所有内容为链上数据观测，不构成投资建议。
