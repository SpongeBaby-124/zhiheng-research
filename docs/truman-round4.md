# 楚门的股市 round4 · expert_v1 + plan-worker（2026-12-19）

- 运行：`runs/truman_round4b_20261219_123747`（12:37→14:34，约 2h）
- 窗口：`scenarios/round2.json`，2025-10-15 起 60 个交易日（day 20376→20435），初始 1000 USDT
- 模型：`deepseek-v4.1-flash` @ OpenCode Go（自己的 key），prompt `expert_v1`（工作票 skill 已改为一律 disclosure）
- 配置：worker 开启；`--review-every 0`（每日决策）；单边费率 0.1%；次日收盘成交

## 结果

| 指标 | round4b | round3（对照） | 同期等权 | 同期 BTC | top7_daily | top7 敞口匹配 |
|---|---|---|---|---|---|---|
| 60 日收益 | **−4.06%** | −2.51% | −4.9% | −18.5% | +16.60% | +7.28% |
| Sharpe | −0.60 | −0.63 | — | — | 1.98 | 2.15 |
| 最大回撤 | −14.0% | −8.1% | — | — | −15.1% | −4.2% |
| 成交笔数 | 171 | 144 | — | — | 239 | 214 |
| 决策 | 64 = 54 publish + 6 wait + 4 work | 64 = 60 publish + 4 work | | | | |
| 平均目标权重和 | 0.437 | 0.334 | — | — | — | — |
| 单币最大权重 | 0.22 | 0.18 | — | — | — | — |

- 权益轨迹：第 3 周高点约 1085（+8.5%），之后回撤到 933（−14.0%），收官 959.37。
- worker：5 张工单全部 done（`khvm_weakness_1107` / `w577_catalyst_1107` / `egzd_spike_1117` / `khvm_surge_1125` / `ewxy_strength_1202`），共 144 次工具调用，单票 80–136 秒。
- 行为：比 round3 略放开了（平均敞口 0.437 vs 0.334，现金约 56%），但整体还是偏保守；「wait」出现了 6 次（round3 为 0）。
- 事件唤醒：`--review-every 0`，本轮未测 `wake_reason`。
- 用量估算（同 round3 口径，cl100k，±10–15%）：planner 入 3.74M / 出 0.13M，worker 入 ≈3.43M，合计 ≈ 730 万 tokens。
- 额度面板实测：周 69%→72%，月 0%→1%（跑前/跑后，均指自己的 OpenCode Go key）。

## 本轮改动的代码（commit cefb7d8）

- `zhiheng/simworld.py: market_reader`：同 id（`ret7d:<sym>:<date>`）事实已存在时直接返回，不再重复 `report`。
  修复前，planner 派 `skill=coverage|market` 的工单会触发 `engine.ingest: evidence ID collision` → 工单 `blocked`（进度上表现为 `work` 后秒间又 publish，worker 一次没跑）；round3 也有 2 张这样的废票。
- `zhiheng/prompts/expert_v1.txt`：工单 skill 从 `disclosure|market|coverage` 改为「一律 disclosure，不要派 market/coverage」。
- 验证：37/37 单测通过；用 day 20378 同款工单做了隔离复现（disclosure 票完成、coverage 票幂等跳过、0 error）。

## 结论

- 同一窗口下，expert_v1 比 round3 略不保守，但 60 日仍是 −4.06%，仍跑输同敞口规则基线（+7.28%）约 11pt；差距仍主要来自选币/时机。
- 下一轮若要判「能力」：`--review-every 5`（≈75 万 planner tokens）能验 wait/事件唤醒分支；但本轮 `--review-every 0`，该分支仍未验证。
