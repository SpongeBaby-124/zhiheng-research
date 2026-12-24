English | [中文](README.zh.md)

> Detailed docs under `docs/` are currently written in Chinese.

# Zhiheng · Autonomous Investment Research Agent

**Project codename:** `zhiheng-research` ｜ **Stage:** offline research-orchestration kernel v0.2 is implemented (no live market feed yet) ｜ **First market adapter:** Binance

**One-line summary: give a research goal, not a list of tickers. Zhiheng discovers candidates within the authorized scope, compares proposals using the facts knowable at the time, and re-judges when the basis changes.**

"Zhi" (知) is knowing what is known right now versus what is not yet known; "Heng" (衡) is weighing candidates — including keeping the current plan — with the same yardstick. Zhiheng is not a Binance-only project. Binance is its first application to a real market; connecting A-shares, Hong Kong stocks, US stocks or other assets changes the data adapters and the mandate scope, not this research method.

## Motivation: why a research report is not enough

Suppose that after yesterday's research, A fits the user's goal better than B. Today one key disclosure from B gets corrected. Yesterday's conclusion may have been perfectly reasonable at the time, but handing yesterday's report to the user today fails to answer the most important questions: **which judgment does the correction touch, has B overtaken A, and is there a previously unshortlisted C?**

This is why Zhiheng does not start from "write a report for a given ticker" but from a long-running research mandate. It freezes each round's material into a fact snapshot and keeps the evidence behind each judgment; it puts investigation and comparison into a constrained process; when new information arrives, it re-examines the current plan and also gives new candidates a chance to challenge it.

## Purpose and audience

It serves a user who wants to set the research direction, horizon and exclusions, but does not want to pick assets one by one, chase every disclosure or re-initiate investigations. The project delivers three verifiable results:

1. **Where the proposal comes from.** The user can see candidate coverage, the comparison rule, the current pick, the strongest alternative, and whether leaving things unchanged is more reasonable.
2. **Why the proposal still holds.** Every decisive judgment traces back to data that was valid at the time. When options cannot be distinguished, it states the gap instead of replacing evidence with a seemingly precise score.
3. **What change would justify a different call.** Each round leaves review conditions, and the next round states clearly "which fact changed and what was adjusted", or "why nothing was adjusted".

"Optimal" here is relative to the user's goal, constraints, candidate scope and knowledge time. It is called optimal under the model only when full coverage of feasible proposals can be proven; otherwise it reports the best within the covered scope, or that no judgment is currently possible. No promise is made about future returns.

## How the product works

**Accept mandate → build fact snapshot → scan and compare candidates → fill gaps that could change the outcome → save this round's proposal and review conditions.**

When a fact is corrected or expires, only the affected judgments are recomputed, then compared again within the full authorized scope. New candidates can trigger a review too, without waiting for the current top pick to fail first. A directed graph expresses evidence-gathering steps and evidence dependencies; no graph database is required.

| Owned by Zhiheng | Pluggable (build in-house or use third-party) |
|---|---|
| Mandate and permissions, fact board and historical snapshots, candidate comparison and adjudication, proposal versions, wake-up conditions | **Market data capability**: list researchable instruments and return observations with source and timestamp. **Research capability**: for a question, return claims, evidence, counter-evidence and gaps. |

The core provides no trading account, order placement, simulated fills or live/paper modes. The connected environment is decided outside. Historical replay validates "what was known at the time and why the judgment was made" — it is not a simulated trading system.

## First-version scope and boundaries

| Milestone | What it must prove |
|---|---|
| M1 · Generic core | With no Binance connection, network or model key, offline facts still allow comparison, evidence invalidation and replay of past conclusions. |
| M2 · First real application | Connect Binance public read-only spot data and deliver independently recomputable results within a defined scope and cut-off. Binance-specific fields stay inside the adapter. |
| M3 · Continuous review | New facts, new candidates or expiry can trigger a review; duplicate messages do not repeatedly change the proposal; incremental updates match a full recomputation on the same snapshot. |

**v0.3 engineering status:** a runnable single-decider / parallel financial-research-worker engine, SQLite fact and task logs, a finite-set comparator, compressed context and an optional model adapter layer are in place. On top of the v0.2 kernel it adds a Binance public read-only spot adapter, recomputable raw dumps, an evidence-verifying research implementation, a deterministic production planner, the `zh` CLI and a daily review runner; the LLM planner has passed small-batch read-only acceptance. The core still contains no trading account or order placement. See the [implementation and acceptance report](docs/m2-m3-report.md). The milestones above are product goals and do not imply all have passed.

**Run first** (from this directory, Python 3.11+, macOS/Linux):

```sh
python3 -m unittest discover -s tests -v
python3 -m zhiheng.demo demo
```

**For the next developer AI:** [Engine handoff and technology choices](docs/engine-handoff.md) is the current engineering entry point (module map, permission/transport boundaries, rerun commands, next steps); [Development and validation spec](docs/development-and-validation.md) keeps the full product goals.

## Start here

- **Product people and collaborators:** this homepage is the entry point for positioning and scope.
- **Implementation AI:** read sections 1–6 of [Development and validation spec](docs/development-and-validation.md), then deliver M1 following sections 8–9; do not start with an exchange integration.
- **Validation AI:** start from section 7 (synthetic data, non-crypto offline acceptance, independent counter-examples), then check M2's real read-only responses. Report "generic core passes" and "Binance adapter passes" separately.
