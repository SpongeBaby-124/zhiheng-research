# R5-Fix：D 组（新配重）账户上下文隔离修复 + 重跑

2026-12-23。起因：对 R5 D 组的审计发现，D 组把模型调用用的 `ROUND.context`（含 `account` / `memory` / `previous` / `jobs`）整包沿用 A 组，只追加 `weighting_assignment`；而 D 的订单/成交/扣费走的是 D 自己从 100,000 起算的回放账户。于是模型看到的「当前持仓 / 权益 / 回撤 / 历史决策 / 最近成交」一直是 A 的，直到 D 与 A 分叉后越来越多天不一致（受影响决策日：W1 46/47、W2 56/58）。

## 口径修订（`runs/prereg_r5_revision1.md`，原预注册未改）

- **共享**：同世界同时点的中立事实（`mandate` / `world` / 剔除 `worker_report` 的 `evidence` / 重新计算的 `ranking`，不用 A 的 prior 裁决并列）。
- **D 自己维护**：`account`、`memory`（positions / equity / cash_pct / peak_equity / drawdown_pct / history / decisions_recent / fills_recent / bench），由 D 自己的逐日回放状态生成；`jobs=[]`、`previous=None`、`revision` 为 D 自己的递增序号。
- 窗口内逐日串行，窗口间互不依赖。

## 阶段一（无模型回归，`scripts/r5_fix.py`）

复现旧 D 的账本（逐 FIX 验收）：120/120 市场日、105/105 决策日账户一致；成交 281 / 375 笔、手续费 952.25 / 1,132.60、期末权益 89,384.790115 / 107,209.744648 与原账本逐项相同。

## 阶段二（仅重跑 W1/W2 的 D 组，`scripts/r5_fix_phase2.py`）

模型 `deepseek-v4.1-flash-1214`（蚂蚁 MaaS）、提示词 `weight_v1`、场景 `round2.json`、预算 400000、单边费 0.1%、次日收盘成交均未改；A/B/C 三组未重跑。

| 窗口 | A 旧版 AI | B 同名单等权 | C 七日排名等权 | D 旧 | **D-Fix** |
|---|---:|---:|---:|---:|---:|
| W1 2025-12-18→2026-02-15 | 87,330.21 (−12.67%) | 91,304.48 (−8.70%) | 89,925.06 (−10.07%) | 89,384.79 (−10.62%) | **91,363.13 (−8.64%)** |
| W2 2026-02-26→2026-04-26 | 101,775.86 (+1.78%) | 105,601.99 (+5.60%) | 106,426.72 (+6.43%) | 107,209.74 (+7.21%) | **106,234.99 (+6.23%)** |

- 对照（D-Fix − 基准）：W1 对 B **+0.06pp**、对 A +4.03pp、对旧 D +1.98pp；W2 对 B **+0.63pp**、对 A +4.45pp、对旧 D −0.98pp。
- 主动配重毛贡献：W1 +0.04pt、W2 +0.62pt；两窗方向相反，**没有稳定优势**（与旧 D 的结论相同）。
- 验收：105/105 决策日、120/120 市场日通过；105 个留存决策全部有效；实际模型调用 107 次（2 次首轮冒烟丢失已留痕于 `incidents.jsonl`，均已重跑）。
- 产物：`runs/r5_fix/phase2/{w1,w2}/`（decisions / daily / fills / orders / calls / summary / prompt 等）、`report.md`、`verification_final.md`。

## 复现

```sh
python scripts/r5_fix.py regression --windows W1,W2        # 阶段一：无模型
python scripts/r5_fix_phase2.py --windows W1,W2            # 阶段二：重跑 D（需模型 key）
python scripts/r5_fix_phase2_verify.py --windows W1,W2 --tag final
```
