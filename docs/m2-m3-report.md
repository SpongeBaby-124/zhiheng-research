# 知衡 M2 / M3 实施与验收报告（v0.3）

日期：2026-12-17　｜　环境：新加坡机 `~/ops/zhiheng`，Python 3.14.9，`pydantic-ai-slim==2.81.0`

v0.2 只交付了离线内核。本次在不动内核契约的前提下补齐：币安只读现货适配器、确定性生产规划器、证据核验研究实现、CLI、每日复核 runner、真实模型规划器验收，并把它作为每日计划任务投运。

> 真实数据评估（验收补卷，回答「能否担当大任」）：见 `docs/real-data-evaluation.md`，原始结果 `~/ops/zhiheng/eval-report.json`。
> 无幸存者偏差（时点宇宙）复测 A 卷：见 `docs/survivorship-free-evaluation.md`，原始结果 `~/ops/zhiheng/eval-sf.json`。
> AI 选币测评集（150 题，10 个模型）：见 `docs/ai-selection-benchmark.md`，题目与榜单在 `bench/`。

## 1. 新增模块

| 模块 | 内容 |
|---|---|
| `zhiheng/binance.py` | 币安公开只读现货（`data-api.binance.vision`，无需密钥/账户）：只取**已收盘**日线，窗口涨幅 = 末收盘/初收盘 − 1（Decimal）；每次原始响应落盘并带 sha256，`endTime` 固定在上一个收盘边界，拒绝未收盘 K 线与非连续 K 线。 |
| `zhiheng/research.py` | `SnapshotResearch.investigate(...)`：对快照内某标的的 live fact 从 raw 响应独立复算，返回带 fact_id/ref 的 findings 或 gaps；不写台账。 |
| `zhiheng/planner.py` | `PolicyPlanner`（生产默认）：只对 ranking 缺口派票（missing→market，conflict→coverage），无缺口时发布并留 24h 复核时点。确定性、零 token、无无效意图。 |
| `zhiheng/runner.py` | 每日一轮：advance 业务时钟 → 逐标的抓已收盘窗口 → 入板（新事实 `replaces` 上一版）→ 启动引擎 → 输出方案/变化/覆盖。含 `verify_ledger` 独立复算、`summary_text` 中文摘要。 |
| `zhiheng/cli.py` | `zh` 命令：`run / status / facts / trace / replay / verify / diff / advance`。 |
| `zhiheng/llm.py` | 真实模型规划器验收：OpenCode Go OpenAI-compatible 端点（带 `x-opencode-session` 头），结构化 `Decision`，记录 SDK token 与耗时；校验模型决策是否能通过引擎 `_check`。 |
| `zhiheng/model_budget.py` | 决策上下文预算由模型决定：读模型目录的 context/output 限额，按 `context_fraction` 算出字节上限；配置必填 `model`，拒绝 `context_bytes` 硬编码。 |
| `configs/binance-spot-7d.json` | 生产委托：15 只 USDT 现货、指标 `ret7d_closed`、来源 `binance-spot-public`。 |

内核（`contracts/ledger/context/engine/providers/executor`）契约未改，仅把 `PLANNER_INSTRUCTIONS` 提为常量并在提示中补充工作票 key 的硬性格式约束。

## 2. 验收证据

### 2.1 离线（M1 + S1–S5）

```
cd ~/ops/zhiheng/zhiheng-research && . ~/ops/zhiheng/.venv/bin/activate
python -m unittest discover -s tests
Ran 29 tests ... OK
```

- 原 16 项（含 pydantic-ai TestModel 的两个结构化角色）全部通过。
- 新增 `tests/test_acceptance.py`：规范第 7 节 S1–S5（已知值排名与最强备选、更正局部重算+回放+幂等、过期不等于 0 且阻断 model_optimal、新证据翻盘、新候选入围+旧快照覆盖 3/3）及冲突/并列稳定反例。
- 新增 `tests/test_runner.py`：跨日替换 lineage、同 tick 幂等（无新计划）、值变但结论不变不算变化、全部过期→undetermined+派票 blocked、单标的取数失败是缺口不是 0、恢复后回到 model_optimal。
- 新增 `tests/test_binance.py`：已收盘窗口与 raw 复算、未收盘 K 线拒绝、数量/连续性校验、raw 被篡改（digest）检出。

### 2.2 真实只读市场冒烟（M2）

生产库首次运行（2026-12-17 18:00 CST）：

```
覆盖 15/15 · 状态 model_optimal
优选 LTCUSDT +12.26%
最强备选 TRXUSDT +3.13%
前三 LTCUSDT +12.26%, TRXUSDT +3.13%, HYPEUSDT -1.18%
```

- 数据窗口：截至 2026-12-16 UTC 日线（7 日已收盘窗口，15 只固定子集）。
- `zh verify --db data/mandate.db` → `checked 15 live facts · ok=True`（从 raw 响应复算全部一致）。
- 独立复算抽查：LTCUSDT 8 根日线首收 35.90 / 末收 40.30 → 12.2563%，与事实 0.12256267 一致。
- 结论只是「指定子集、指定历史指标下的排名」，不是全市场最优，也不构成收益承诺。

### 2.3 真实模型规划器验收（M2 第 3 步）

```
PYDANTIC_AI_NO_BANNER=1 python -m zhiheng.llm --out ~/ops/zhiheng/llm-acceptance.json
```

模型 `deepseek-v4.1-flash`（OpenCode Go），两个只读场景：

| 场景 | 模型动作 | 通过引擎校验 | 输入/输出 token | 耗时 |
|---|---|---|---|---|
| 快照完整（A=6,B=4） | publish，采纳程序排名 A | 是 | 966 / 172 | 4.5s |
| 缺 B（A=6） | work，新增 `cov-B` 覆盖票 | 是 | 905 / 490 | 7.8s |

合计 1871 入 / 662 出 token，2/2 有效。按列表价估算成本 ≈ 0.0007 美元（≈，非账单口径；缓存读 640 token）。首轮曾出现模型生成非法 key（含冒号）被引擎 `_check` 拒绝，已在 `PLANNER_INSTRUCTIONS` 写明 key 字符集/长度/不重复约束后复测通过。这证明非法意图会被拒绝而不是被执行。

注意：生产每日路径用 `PolicyPlanner`（确定性），不调用模型；LLM 规划器通过验收、可在 `llm.py` 基础上按需切换，但不在默认链路里，避免额度、时延和非法输出影响每日发布。

### 2.4 持续复核（M3）

- 复核触发：业务时钟推进到 `review_at`、新事实入板、新候选 `admit`、证据到期；由每日 runner 的 `advance` + 新日线事实驱动。
- 幂等：同 tick 重跑无新计划；同 id 同内容事实重投不新计划；更正必须 `replaces` 旧事实且 `available` 不早于旧事实。
- 增量/全量：内核每次从日志重建完整状态与排名（无缓存增量），同快照 `replay` 与当时发布一致，`compare` 即全量重算，因此不存在增量漂移。
- 旧快照不可被新数据污染：回放旧 revision 仍得旧结论（S2/S5）。

## 3. 生产部署

- 库：`~/ops/zhiheng/data/mandate.db`；raw：`~/ops/zhiheng/data/raw/klines/`。
- 配置：`~/ops/zhiheng/config.json`（= `configs/binance-spot-7d.json` 副本）。
- 脚本：`~/.hermes/scripts/zhiheng-daily.sh`（先 `zh verify`，再 `zh run --weekly-digest`）。
- 计划任务：`34ab7b1e1d66`，每天 08:20 CST，无变化静默，周一也发日报，变化时推 QQ。
- 推送级别：只在「优选/状态/最强备选/缺口」变化或周一时输出；`立值变化但结论不变` 不推。

## 4. 尚未做 / 已知限制

1. **不含交易执行**：核心按规范不持有账户/密钥/下单逻辑，当前也不 allow 任何「买入」动作；方案只是排名与依据。
2. 单一数据来源（币安公开只读现货），没有第二来源处理冲突；冲突只会被标出。
3. 固定 15 只标的，不做每日全市场自动发现（`admit` 机制在，但生产未自动刷新目录）。
4. 单一指标（7 日已收盘涨幅），不是完整投资目标函数/组合优化。
5. 公网镜像 endpoint（`data-api.binance.vision`）可用性依赖第三方，失败按缺口处理（undetermined）不伪造数据。
6. LLM 规划器仅验收，不在生产默认路径。

## 5. 复跑命令

```sh
cd ~/ops/zhiheng
. .venv/bin/activate
zh status --db data/mandate.db
zh facts --db data/mandate.db | head
zh verify --db data/mandate.db
zh run --config config.json --db data/mandate.db --always
zh replay --db data/mandate.db --revision <rev>
```
