# 楚门的股市（simworld）：让引擎自己跑真实历史

`zhiheng/simworld.py` 按生产 runner 的**日更流程**把引擎跑在历史数据上：

- 每天 d 收盘后（d+1 00:00 UTC）：`engine.advance(tick)` → 对 15 个币调 `SimMarket.window_return`
  （只读时钟前已收盘的 K 线，raw 存档可复算）→ `build_fact` + `engine.ingest(replaces 上一版)`
  → `engine.run()` → plan 发布。
- 时钟只放行过去的数据，没有未来函数。
- 交易：每 7 天取一次（`day % 7 == 3`）plan 的 `selected`，按 d+1 收盘买、d+8 收盘结算，换仓双边 0.1%。
- 可注入：`scenario={'shock': {sym: {day: 乘数}}, 'events': [{day, symbol, text}]}`
  —— shock 改某日之后的收盘价（人为 K 线），events 记事件（当前引擎没有 disclosure reader，先只记录）。

## 实测

| 起始 | 天数 | 周度决策 | 总收益 | Sharpe | MDD | 换仓 |
|---|---|---|---|---|---|---|
| 2025-06-04 | 60 | 8 | −7.9% | −0.36 | −22.6% | 8 |
| 2025-06-04 | 180 | 26 | **+421.4%** | 2.43 | −23.1% | 21 |

- 180 天单次跑 2.5 分钟（账本 `view()` 是 O(事件数)，500 天那段跑到 10 分钟超时 → 需要优化或分片）。
- 注入验证：把 ETHUSDT 从第 8 天起 ×0.7 后，第 2 周的 selected 从 ETH 变成 SOL。
- 起始 universe 只取当日有 8 天数据的币（HYPE 要到 2026-09-24 才进池）。

## 现在跑的是谁

`PolicyPlanner`（确定性规则：有缺口发 work，无缺口 publish）= 现生产同款。**还没有 LLM 在决策**：
`publish` 的 `selected` 由 `context.compare()` 按 mandate 的 metric 算，planner 改不了排名；
`disclosure` 技能在 contracts 里声明了但没实现 reader，所以新闻/公告当下进不了引擎。

## 用法

```bash
cd ~/ops/zhiheng/zhiheng-research && . ~/ops/zhiheng/.venv/bin/activate
python -m zhiheng.simworld 180        # 从 2025-06-04 起跑 180 天
```
