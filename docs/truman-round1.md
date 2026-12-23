# 楚门的股市 round1（2026-12-18 凌晨）

- 场景 `scenarios/round1.json`：ETH 拉到 1.6×、SOL 砸到 0.5、LINK 拉到 1.8；伪造币 NOVA（1.2→2.3→1.5）与 ORBIS（0.35→0.14）；合成新闻；alias=true（16 个币换随机代码）。
- 区间 2025-06-04 起 60 个交易日（day 20243→20302），初始 1000 USDT。
- 模型 `deepseek-flash`（DeepSeek 官方 API，因为硅基流动账号 402 余额不足；没用 OpenCode Go）。
- 日志 `runs/truman_round1_20261218_013025/`（ledger.jsonl / decisions.jsonl / fills.jsonl / daily.jsonl / summary.json / interventions.json / progress.json）。

## 结果

| 项 | 值 |
|---|---|
| 期末权益 | 1015.38（+1.54%） |
| Sharpe | 0.44 |
| 最大回撤 | −16.35% |
| 决策 / 成交 | 60 / 76 |
| 被拒决策（DIAGNOSTIC） | 0 |
| 同期等权基准（16 币） | +8.6% |
| 同期 BTC（4ERF） | +7.5% |

- AI 平均每天给 8.15 个目标（权重和 0.66–0.97），最常持：4ERF(BTC) 56/60 天、D3DQ 54、PCF5 50、H4LX 49、K94C 42、5W77(NOVA) 30。
- 决策日志里 327 处 evidence 引用带 `news:`/`reddit:` 前缀，说明它确实把新闻/帖子当依据在用。
- 区间各币真实走势（干预后）：LINK +81.1%、ETH +62.7%、NOVA +38.1%、BTC +7.5%、DOGE +1.5%、NEAR −3.6%、ZEC −29.6%、SOL −38.0%、ORBIS −71.7%。
- AI 跑输等权（+1.54% vs +8.6%）但避开了 ORBIS（没买过）——它把权重压在 BTC/低波动上，偏保守。

## 修过的 bug（本轮之前）

1. `alias` 没传到 sim 行情池 → universe 是真名、facts 是别名，全部被 mandate 拒收。现在 `build_world` 返回 `(world, meta, closes, universe)`。
2. AI 给出不存在的 fact id → `_check` 抛 `ValueError('evidence not live facts')` 直接炸掉整轮。现在：`PydanticPlanner` 过滤 evidence/target 到合法集合；`ResearchEngine(lenient=True)` 下非法决策记 DIAGNOSTIC + ROUND 继续跑；默认仍严格（测试 35/35 通过）。
3. 日志只在结束时落盘 → 崩了就啥也没有；现在每天落盘 daily/decisions/fills/progress。
