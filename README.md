# 知衡 · 自主投研引擎（核心）

**一句话：给一个长期研究目标，而不是给一个标的。** 知衡把当前时点可知的材料冻结成事实快照，让 agent 在授权范围内发现候选、主动开研究工单，再输出**目标组合权重 + 理由 + 复核条件**；下次唤醒时说明「因为哪条事实变化，改了什么」或「为什么不该动」。

> 研究原型，不是投资顾问系统。完整模拟市场回测（匿名币/伪造币/合成新闻、全 AI 决策）见姊妹项目 **楚门的股市**：<https://github.com/xiaoxi-kobo/chumen-stock-market>。

## 它解决什么

一份昨天的研报回答不了今天的问题：新披露更正后，**它触及了哪项判断？B 是否已超过 A？之前没入围的 C 有没有变强？** 知衡围绕「可复核」设计：

- **事实有出处、有有效期**：每条 Fact 带 `subject / metric / value / source / ref / available_at / expires`，过期即失效（`engine.py`、`context.py`、`contracts.py`）。
- **候选从全授权范围里找**：不只复核已选中的，也允许新候选挑战当前选择；比较规则冻结在 mandate 里。
- **两种动作**：`work`（开研究工单，让 worker 自己找证据）/ `publish`（给出目标权重）；另有引擎级 `wait` 语义 = 保持实际持仓、不出新订单（`tests/test_engine.py::WaitSemanticsTests`）。
- **记账即证据**：决策/事实/工单/成交全部落 JSONL 账本，可回放、可拒收（`ValueError` 即拒绝非法决策，不静默修补）。

## 目录

```
zhiheng/
  contracts.py    Fact / Decision / Target / Ticket 数据契约
  engine.py       决策状态机：ingest → run → 校验 → 落账
  ledger.py       只追加 + 事务的 JSONL 账本
  context.py      live facts / 上下文构建
  planner.py      规则 planner（仅作对照；主实验用 AI planner）
  runner.py       数据源 -> Fact 适配、配置加载
  research.py     研究编排
  executor.py     工单执行
  llm.py          LLM planner / worker（pydantic-ai 可选依赖）
  providers.py    提示词加载
  prompts/        planner / worker 提示词（示例实验版本）
  broker.py       目标权重 -> 订单（按授权约束）
  runner.py / binance.py / model_budget.py 等
scripts/          公开数据抓取脚本（Binance K 线 / Google News / Reddit / DefiLlama / FRED / Binance 公告）
tests/            unittest（37 项：协议、账本、预算、wait 语义等）
docs/            设计文档：engine-handoff、plan-target-portfolio、development-and-validation、survivorship-free-evaluation
```

## 快速开始

```bash
pip install -e ".[model]"        # 仅用核心引擎不需要 model extra
python -m unittest discover -s tests -v
```

用 AI planner 需要 OpenAI 兼容的模型 API；key **只**通过环境变量传入（例如 `OPENCODE_GO_API_KEY`），仓库里没有任何凭证。

数据（可选，跑真实数据实验用）：

```bash
python scripts/fetch_binance_klines_all.py --start 2024-01-01   # -> data/eval/klines-<SYM>.json
python scripts/fetch_gnews.py ...      # Google News（需自备查询词）
python scripts/fetch_reddit.py ...     # Reddit 公开 JSON
python scripts/fetch_fred.py           # 宏观序列
python scripts/fetch_defillama.py      # TVL / 稳定币
python scripts/fetch_binance_ann.py    # 交易所公告
```

> 数据抓取脚本只使用公开端点；请自行遵守目标站点的使用条款与频率限制。注意交易所「当前交易对」列表天然不含已退市币，做严谨回测时需补 history（见 `docs/survivorship-free-evaluation.md`）。

## 关键设计约束

1. **禁止开卷**：考 AI 决策只能用「当时可知」的数据（`available_ms <= tick`）；`docs/development-and-validation.md` 里有污染控制与时间切分讨论。
2. **不要用提示词修协议**：`wait` 是引擎语义，不是「重新发布昨天权重」；单测直接断言「价格变了 + AI 维持实际持仓 → 0 新订单」。
3. **动作只给权重，不给数量**：`Decision.target` 是 0..1 的目标组合权重（和 ≤ 1，余额为现金；空列表 = 有意清仓），订单由执行层按持仓快照计算。
4. **理由必须可证伪**：`why_better` 说明相对现仓最重要的变化；`rejudge_if` 写下一个可观察的改判条件。
5. **不因权限跳过验证**：非法决策拒收并留 `DIAGNOSTIC`，不吞掉。

## 已知边界

- 数据适配以加密现货为主（首个市场），但引擎本身与资产类别无关；换市场改数据适配和 mandate。
- 账本 `view()` 在大历史下接近 O(n^2.2)，超长回测需要分片。
- LLM 层依赖 `pydantic-ai-slim==2.81.0`（可选装）。
- 本仓库只包含引擎与通用数据层；楚门的股市的实验脚本、场景、报告在另一个仓库。

## License

MIT + NO CLAUDE (MITNC-1.0) — MIT-style permissions, with Anthropic and its affiliates (Claude, Claude Code, ClaudeBot, etc.) excluded as Excluded Parties. See [LICENSE](LICENSE).
