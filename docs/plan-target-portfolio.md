# plan 升级：目标组合 + 理由（AI 结论）与程序的订单/成交分层

## 1. 决策输入（AI 同时看市场与账户）

`context.packet` 新增 `account` 段（来自账本 `ACCOUNT` 事件，每次 wake 前写入）：

```json
{"cash": 1000.0, "positions": {"XRPUSDT": 430.4}, "prices": {...}, "equity": 1032.1,
 "open_orders": [{"symbol": "XRPUSDT", "side": "buy", "qty": 430.4, "due_day": 20248}],
 "as_of": 486696}
```

没有 `account` 时，plan 只能做市场研究（`plan.orders = null`），不会声称在建仓。

## 2. plan 的结论 = 目标组合，不是单币

`contracts.Decision` 新增（都有默认值，旧调用不受影响）：

| 字段 | 含义 |
|---|---|
| `target: list[Target]` | 目标权重 `{symbol, weight}`，0..1，总和 ≤1，**只给权重不给数量** |
| `why_better: str` | 为什么这个目标比持有现状好 |
| `evidence: list[str]` | 依赖的 fact id（必须是本轮 live fact） |
| `rejudge_if: str` | 什么变化会让它改判 |

`engine._check` 校验：target 仅允许 publish；symbol ∈ universe 且不重复；weight ∈ [0,1]；总和 ≤1；
evidence ⊆ live_facts；why_better 非空。`engine.decide` 在 publish 时把 target/理由写进 `PLAN`。

## 3. 程序算订单，并按真实回执更新持仓

`zhiheng/broker.py: compute_orders(target, account, fee=0.001, step=1e-6, min_notional=10, max_weight=1)`：
按账户快照（现金、持仓、价格）和目标权重算差额 → 先卖后买 → 校验权重上限、权重和、现金（含费）、精度（step）、最小名义金额；
返回 `orders[{symbol, side, qty, est_price, est_notional, est_fee}]`，写进 `plan['orders']`。
**AI 不写数量**；部分成交由 simworld 的 `fill_ratio` 模拟，按实际成交量更新持仓，下一轮从真实仓位重算。

## 4. 楚门的股市的全量日志

`zhiheng/simworld.py`：日更、ACCOUNT 快照、引擎跑、每周（`day%7==3`）挂单次日 close 成交、逐日盯市。
每次运行写 `runs/truman_<ts>/`：

| 文件 | 内容 |
|---|---|
| `ledger.jsonl` | 账本全部事件（OPEN/FACT/TICKET/ROUND/PLAN/ACCOUNT…），ROUND 里含完整 ctx 与 decision |
| `decisions.jsonl` | 每轮 plan 的 action/reason/target/why_better/evidence/rejudge_if |
| `fills.jsonl` | 成交回执（含 partial 标记） |
| `daily.jsonl` | 每日 equity/cash/positions/target/orders |
| `summary.json` | start_day、days、final_equity、total_pct、sharpe、fills |

## 5. 就绪度（2026-12-18）

- `python -m unittest discover -s tests` 35/35 OK。
- 规则 planner（PolicyPlanner）20 天 sim 跑通：20 decisions、5 fills、无异常。
- AI planner（deepseek-v4.1-flash）2 天 sim 跑通：publish 带 target 权重 + why_better + evidence（4 条）+ rejudge_if。
- 待补数据/配置：disclosure（新闻/公告）reader 未实现；funding 只 BTC/ETH；交易所 lot/step、minNotional、滑点未从
  exchangeInfo 拉；账本 O(n²) 使 500 天超时（180 天约 2.5 分钟）。

## 6. 输入层：市场数据 + 新闻（2026-12-18）

`zhiheng/worlddata.py`（WorldData）把每天的世界事实变成账本 Fact（source=`world`）：

| metric | 说明 | 覆盖 |
|---|---|---|
| ret1d_pct / ret30d_pct | 1 日 / 30 日涨跌% | 全部成分币 |
| vol30_pct | 30 日日均波动年化% | 全部 |
| dd30_pct | 距 30 日高点回撤% | 全部 |
| qv24_musd | 24h 成交额（百万 USD） | 全部 |
| funding_3d | 近 3 天累计资金费率% | 仅 BTC/ETH |
| fng | 恐慌贪婪指数（挂 BTCUSDT，代表全市场） | 按日，2018→ |
| news | 新闻标题，挂标题提到的币 | gnews + binance_ann |
| macro_news | 没提到成分币但含 fed/cpi/etf/hack… 的宏观新闻，挂 BTCUSDT | 同上 |

数据源：`data/news/gnews.jsonl`（`scripts/fetch_gnews.py` 用 Google News RSS `after:/before:` 按周切片抓 2025-06-01→，
每请求间隔 10s 防 429）、`data/news/binance_ann.jsonl`（1288 条 listing/delisting）、`data/news/funding.json`（BTC/ETH）、
`data/news/fng.json`（alternative.me，3238 天）。

`context.world` 每日写入一个 WORLD 事件（日期、事实数、FNG、当日新闻数）；`WORLD` 与 `ACCOUNT` 都不计 rev。

## 7. 规则 planner 退出实验

`simworld.run_world(..., planner=...)` 不再默认 `PolicyPlanner`（不传直接 `ValueError`）。
`PLANNER_INSTRUCTIONS` 改为：ranking/selected 只是 `mandate.metric` 的单指标参考，不是命令；
AI 必须综合市场/新闻/全局证据给 target（可分散、可全现金）。实测 2 天 smoke：ctx 162 条事实
（ret30 28、vol30 28、dd30 28、qv24 28、ret1d 28、ret7d 14、funding 4、fng 2、news 2），
AI 给出 TRX 50% / BTC 22% / BNB 13% / 现金 15%，理由引用 ret30、vol30、dd30、FNG、funding。

## 8. 楚门的股市的干预层（2026-12-18）

`zhiheng/interventions.py` + `simworld.build_world(closes, universe, scenario)`，scenario JSON：

```json
{"price_paths":[{"symbol":"ETHUSDT","day":20250,"levels":[1.0,1.15,1.35,1.6,1.5]}],
 "synthetic_news": true, "alias": true}
```

- `price_paths`：levels 是相对原收盘价的水平倍数，自 day 起逐日套用（超出则沿用末值）；可造暴涨、崩盘、V 形反转。
- `synthetic_news`：按每条路径方向/幅度生成 1–2 条配套标题（模板随机种子固定、可复现），幅度 ≥40% 再配一条宏观新闻；`source=synthetic`。
- `alias`：把成分币换成随机代码（如 BTCUSDT→4ERFUSDT），**并把新闻/Reddit 标题里的真名一并替换**，防止 AI 用记忆认出真币作弊；新闻匹配同时认代码和原名。
- 运行：`python -m zhiheng.simworld 60 scenarios/demo_interventions.json`；日志目录多写 `interventions.json`（含 alias 映射与价格路径，作为评分 ground truth）。
- 实测（seed=11）：ETH +15/35/60% 路径、SOL 跌到 0.5、23 天 1 只，事实里出现 3 条合成新闻（含 "D3DQ 基金会公告解锁延期"），alias 把 BTC 换成 4ERF 后标题也同步替换。
