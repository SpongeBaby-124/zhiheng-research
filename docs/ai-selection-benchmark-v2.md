# 知衡 · AI 选币测评集 v2（信息增强版）

## 0. 与 v1 的差别

- 同一批 150 个周度选币题（77 盲测 / 73 开放题），**标签与交易口径完全不变**：d 日收盘给信息 → d+1 收盘买入 → d+8 收盘卖出；CASH 记 0；首仓 0.1%、换仓 0.2%。
- 题面信息增强（median 5,405 字符，v1 约 1,050；prompt ~2,600 vs ~1,050 tokens）：
  1. 每币 1/3/7/14/30/60 日涨幅、波动、回撤、成交量、上市年龄
  2. 横截面排名（动量/波动/成交量的池内位次）
  3. 池广度、换手率
  4. BTC/ETH 资金费率（`data/news/funding.json`，3,193 条）
  5. Binance 官方公告（上新/下架/空投，1,288 条，2024-01-03..2026-12-16）
- GDELT 媒体头条未纳入（API 全节点不稳定 429，已放弃并留档）。
- 构建脚本 `scripts/build_bench_v2.py`，数据 `bench_v2/items.jsonl`、`bench_v2/labels.jsonl`、`bench_v2/manifest.json`。

## 1. 盲测主榜（77 周，2025-06-01 → 2026-11-17）

| 模型 | 总收益 | Sharpe | MDD | 胜率 | hit | 周均超额% | excess t | 现金 |
|---|---|---|---|---|---|---|---|---|
| qwen3.8-max | +71.7% | 0.81 | −55.1% | 51% | 49% | +3.05 | 1.97 | 8% |
| deepseek-v4.1-flash | +46.8% | 0.75 | −66.3% | 47% | 47% | +3.06 | 1.89 | 4% |
| kimi-k3 | +21.2% | 0.61 | −58.8% | 50% | 49% | +2.60 | 1.83 | 1% |
| glm-5.3 | −1.2% | 0.49 | −76.3% | 51% | 53% | +2.38 | 1.63 | 3% |
| gpt-6-luna | −14.0% | 0.39 | −69.8% | 46% | 44% | +2.17 | 1.42 | 0% |
| gemini-4-argon | −22.8% | 0.11 | −72.4% | 52% | 56% | +1.47 | 1.31 | 20% |
| claude-haiku-5-5 | −67.8% | −0.31 | −78.1% | 36% | 33% | +0.72 | 0.50 | 42% |
| rule_top1_7d | −71.8% | 0.28 | −89.7% | 40% | 48% | +2.16 | 1.05 | 0% |
| equal_weight | −67.9% | −1.13 | −75.9% | 42% | 100% | 0.00 | – | 0% |
| btc_hold | −42.3% | −0.72 | −51.3% | 46% | 61% | +0.62 | 1.20 | 0% |

全员 77/77 有效 pick、0 error。7 个模型中有 4 个（qwen、flash、kimi、glm）跑赢 BTC（−42.3%），但均未显著超过等权基准（excess t 最高 1.97）。

## 2. 严格盲测子集（2026-07-01 起，20 周）

| 模型 | 总收益 | Sharpe | MDD | excess t | 现金 |
|---|---|---|---|---|---|
| deepseek-v4.1-flash | +111.5% | 1.93 | −50.7% | 1.87 | 0% |
| glm-5.3 | +94.0% | 1.79 | −54.7% | 1.78 | 0% |
| qwen3.8-max | +85.9% | 1.71 | −43.8% | 1.60 | 10% |
| kimi-k3 | +44.7% | 1.29 | −50.6% | 1.54 | 0% |
| gemini-4-argon | +27.1% | 1.06 | −33.8% | 1.04 | 20% |
| claude-haiku-5-5 | +18.6% | 0.86 | −31.0% | 1.00 | 40% |
| gpt-6-luna | −22.8% | 0.01 | −58.9% | 0.41 | 0% |
| btc_hold | −2.9% | 0.05 | −28.4% | 1.23 | 0% |

## 3. v1 → v2（同 77 周盲测）

| 模型 | v1 总收益 | v2 总收益 | 变化 |
|---|---|---|---|
| qwen3.8-max | +153.9% | +71.7% | −82.2pt |
| deepseek-v4.1-flash | +41.3% | +46.8% | +5.5pt |
| kimi-k3 | −47.9% | +21.2% | +69.1pt |
| glm-5.3 | −56.7% | −1.2% | +55.5pt |
| gemini-4-argon | +18.7% | −22.8% | −41.5pt |
| gpt-6-luna | +1.7% | −14.0% | −15.7pt |
| claude-haiku-5-5 | −34.9% | −67.8% | −32.9pt |

**结论**：信息增强不保证变好。qwen3.8-max 从第一掉到 v2 第一但仍腰斩；kimi-k3、glm-5.3 明显反弹；gemini、haiku 更差。差异可能来自随机性，n=77 时单模型总收益标准差可达 ±50pt。

**口径提示（重要）**：v2 中 flash、glm-5.3 跑在硅基流动（`api.siliconflow.cn`），其余 5 个跑在新 OpenCode Go key；v1 全部跑在 Go key。provider 差异（量化/版本/采样默认值）与题面增强效应混在一起，不能把 v1→v2 变化全部归因于题面。硅基余额已耗尽（402），原计划的硅基 v1 基线（`bench_v1_sf/`，只完成 flash 75/150、glm 1/77）作废。

**同一模型换 provider / key 的复核（2025-12-18，77 周盲测，全部 0 error）**：

| 模型 | 题面 | key | 总收益 | Sharpe | excess t |
|---|---|---|---|---|---|
| deepseek-v4.1-flash | v1 | 旧 OpenCode key | +41.3% | 0.62 | 2.44 |
| deepseek-v4.1-flash | v1 | 同学新 OpenCode key | −22.8% | 0.11 | 1.59 |
| deepseek-v4.1-flash | v2 | 硅基流动 | +46.8% | 0.75 | 1.89 |
| deepseek-v4.1-flash | v2 | 同学新 OpenCode key | −14.7% | 0.42 | 1.41 |

结果文件：`bench/results_flash_oc_v1_newkey.jsonl`、`bench_v2/results_flash_oc.jsonl`（新 key）。
→ 同名模型换 provider/key 后，77 周盲测总收益能差 50–70 个百分点；题面 v1→v2 的 +5.5pt「提升」在新 key 上变成 −8pt。**不能把 v1/v2 差异归因于题面**，单次 77 周成绩的方差/提供方效应远大于增强效应。上表 v2 硅基那行据此只能当「硅基这家当时的表现」看。

## 4. 复跑

```bash
cd ~/ops/zhiheng/zhiheng-research && . ~/ops/zhiheng/.venv/bin/activate
# 硅基流动
python scripts/run_bench_llm.py --base-url https://api.siliconflow.cn/v1 \
  --items bench_v2/items.jsonl --split blind \
  --models 'deepseek-v4.1-flash=deepseek-ai/DeepSeek-V4.1-Flash,glm-5.3=zai-org/GLM-5.3' \
  --concurrency 2 --out bench_v2/results_sf.jsonl
# OpenCode Go
python scripts/run_bench_llm.py --items bench_v2/items.jsonl --split blind \
  --models qwen3.8-max,gemini-4-argon,claude-haiku-5-5,gpt-6-luna,kimi-k3 \
  --concurrency 8 --out bench_v2/results.jsonl
# 合并去重 + 打分
python scripts/score_bench.py --labels bench_v2/labels.jsonl \
  --results bench_v2/results_combined.jsonl --out bench_v2/leaderboard.json
```

已删：deepseek-v4-pro、kimi-k2.6、qwen3.8-27b（同名族内非最强 / 太老），结果留档在 `bench_v2/results_dropped_*.jsonl`。
