# round3 前的改造（2026-12-18）

按 round2 复盘的 5 点要求改的，代码改动见同 commit。

## 1. 数据 bug 修复（round2 模型完全没看到的）

| 问题 | 修法 |
|---|---|
| 宏观 6 条 / fng / tvl_busd / stablecoin_busd / macro_news 全被 `Fact.validate` 拒（`fact outside mandate`，一天丢 11 条） | worlddata 给它们的 `subject` 改成哨兵 `'MARKET'`，`contracts.Fact.validate` 放行 `MARKET` |
| `qv24_musd` 从未生成（qvol 用真实币名、alias 后没重映射） | `build_world` 在 anonymize 后用 mapping 重映射 qvol |
| 合成新闻的 `ref` 是 `synthetic://...`，模型直接说「合成消息偏多」把它打折 | 改成 `https://news.google.com/rss/articles/...` 形式 |
| `publish` 空 target 会静默回退成「排名第一满仓」（round2 有几天模型想空仓反被满仓） | `engine.decide` 空 target = 全现金（清仓），prompt 也写明 |

验证：day 20390 的 world facts 现在 0 条被拒；OK 含 qv24×16、macro×6、tvl/stable/fng、news、reddit。

## 2. 调仓节奏：AI 每次决策说了算

`run_world` 不再 `d % 7 == 3` 才挂单：只要当天产生了新的 PLAN 事件且带 orders，就排到次日收盘成交。
round2 的「60 次决策只有 8 天成交」→ 现在 3 天 smoke 就有 3 次决策 7 笔成交。

## 3. 模型记忆（`MEMORY` 事件 → `context.memory`）

每天在决策前写一条 `MEMORY` 账本事件，packet 带进上下文：

- `positions`（当前持仓权重）/ `cash_pct` / `equity` / `peak_equity` / `drawdown_pct`
- `history`：近 30 天每日 `{day,date,equity,cash_pct,n_pos}`
- `decisions_recent`：最近 8 次决策（target + why_better 摘要 + reason 摘要）
- `fills_recent`：最近 12 笔成交
- `news_archive`：近 14 天旧新闻标题（每天前 25 条）→ "回溯过去的信息"
- `note`：旧证据 id 已过期，evidence 只能引本轮 evidence 里的 id

## 4. 投资纪律（prompt，不是硬上限）

`PLANNER_INSTRUCTIONS` 改口径：目标是长期留在桌上、保有东山再起的能力；**没有集中度上限**（单币可到 1.0）；
每次调仓前先算最坏情形（最重仓币一周腰斩账户还剩多少）；不要因单日波动打脸式换仓；`memory.drawdown_pct` 当生存仪表盘。

## 5. plan-worker 模式：通用 worker（带只读工具，按需取数）

- `zhiheng/llm.py: make_worker()` 返回工厂 `build(tools)->Agent`：每当 planner 开一张
  `Ticket(skill='disclosure', subject, question, acceptance, requires?)`，engine 的 worker 线程调 `disclosure_reader`（simworld 里），
  按**当前 sim 时点**绑定 7 个只读工具再建 agent。工具名与能力：
  - `get_universe()` 标的列表；`get_account()` 持仓权重/现金/权益/峰值/回撤；`get_history(days<=60)` 历史摘要+决策+成交
  - `get_market(symbol, lookback_days<=120)` 日线收盘、1/7/30 日收益、30 日波动与最大回撤、qv24 及 fact id
  - `search_news(query, subject, days<=60, limit<=40)` 搜新闻/帖子原文（含归档旧闻，只给 available<=tick 的）
  - `get_macro()` 最新 fng/tvl/stablecoin/macro_* 与宏观新闻；`get_fact(id)` 取一条事实全文
- **无未来函数**：工具在 reader 开头把 `available<=tick` 的 FACT 快照进内存，行情只用 `day<=today` 的收盘；sqlite 连接不能跨线程，
  所以快照必须在事件循环线程里做（pydantic-ai 会把同步工具丢线程池跑，踩过 `sqlite3.ProgrammingError: SQLite objects created in a thread`）。
- worker 自己决定调用哪些工具、调几次（实测 1 次工单 11 次工具调用、44 s）；输出 `WorkerAnswer{answer, confidence, findings, evidence, caveats}`，
  回一条 `metric='worker_report'` 的 Fact（value 是收缩后的 JSON ≤1000 字符；id `worker:<key>:<subject>:<tick>`，48h 过期），planner 下一轮可在 evidence 引用。
- 每次工单的工具调用序列、参数、耗时、回答落 `worker_calls.jsonl`（run 目录），可审计它到底查了什么、有没有乱编 fact id。
- 不再有每天固定跑的新闻摘要；`run_truman.py` 默认带 worker（`--no-worker` 则 skills 退回 market/coverage），engine timeout 180→420 s。

## 验证

- 单测 36/36 通过
- 3 天 smoke（`runs/truman_r3smoke_20261218_110204`）：3 decisions / 7 fills / ctx ~76–140KB（这是旧新闻摘要版的记录）；2 天 plan-worker smoke：`runs/truman_r3smoke2_20261218_112043`
- 60 天 round3 正在跑：`--days 60 --out-tag round3 --scenario scenarios/round2.json --start 2025-10-15`（plan-worker 版）
