"""规则基线（无 LLM、无未来函数）：同一 simworld、同一场景、同一执行/费用口径。

1) top7_daily: 每天按当时可见的 ret7d_closed 取前 7 名，等权、满仓（权重和=1），次日收盘成交。
2) top7_exposure_matched: 选币仍是 top7 等权，但每天的总权重 = AI（round3 记录）当天的目标权重和，
   余下现金。用于区分「挑币」与「总敞口/择时」各自的贡献。

用法: python scripts/run_rule_baselines.py --ai-decisions runs/truman_round3_20261218_113404/decisions.jsonl
"""
import argparse, asyncio, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zhiheng.simworld import load_closes, build_world, run_world
from zhiheng.contracts import Decision, Target


def top7(ctx):
    best = {}
    for e in ctx.get('evidence') or []:
        if e.get('metric') != 'ret7d_closed':
            continue
        try:
            v = float(e['value'])
        except Exception:
            continue
        s = e['subject']
        if s not in best or v > best[s]:
            best[s] = v
    return [s for s, _ in sorted(best.items(), key=lambda kv: -kv[1])][:7]


def make_planner(exposure=None):
    async def planner(ctx):
        ranked = top7(ctx)
        expo = 1.0
        if exposure is not None:
            day = (ctx.get('as_of') or 0) // 24 - 1
            expo = max(0.0, min(1.0, float(exposure.get(day, 0.0))))
        w = round(expo / len(ranked), 6) if ranked else 0.0
        tg = [Target(s, w) for s in ranked if w > 0]
        if not tg:
            return Decision('wait', '无候选或敞口为 0：保持现金')
        return Decision('publish', f'规则基线评复核完成：top7(ret7d_closed) 等权，总权 {expo:.2f}',
                        target=tg, why_better=f'规则基线：7 日动量前 7 等权，总敞口 {expo:.2f}')
    return planner


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--scenario', default='scenarios/round2.json')
    ap.add_argument('--start', type=int, default=20376)
    ap.add_argument('--days', type=int, default=60)
    ap.add_argument('--ai-decisions', default=None, help='可选：AI 决策 decisions.jsonl，用于敞口匹配基线')
    a = ap.parse_args()

    uni = list(json.loads((ROOT / 'configs/binance-spot-7d.json').read_text(encoding='utf-8'))['universe'])
    closes = load_closes(uni)
    scen = json.loads((ROOT / a.scenario).read_text(encoding='utf-8'))
    world, meta, closes, uni = build_world(closes, uni, scen, seed=11)

    expo = {}
    if a.ai_decisions and Path(a.ai_decisions).exists():
        for line in open(a.ai_decisions, encoding='utf-8'):
            if not line.strip():
                continue
            d = json.loads(line)
            if d.get('action') == 'publish' and isinstance(d.get('target'), list):
                expo[d['day']] = sum(float(t['weight']) for t in d['target'])
    else:
        print('skip top7_exposure_matched: 无 --ai-decisions', flush=True)

    results = {}
    arms = [('top7_daily', make_planner(None))]
    if expo: arms.append(('top7_exposure_matched', make_planner(expo)))
    for name, planner in arms:
        ld = ROOT / 'runs' / f'rule_{name}_{a.start}_{a.days}'
        out = asyncio.run(run_world(closes, a.start, a.days, scenario=scen, world=world,
                                    planner=planner, timeout=60, log_dir=ld, worker=None))
        results[name] = out['summary']
        print(name, json.dumps(out['summary'], ensure_ascii=False))
    (ROOT / 'runs' / 'rule_baselines.json').parent.mkdir(parents=True, exist_ok=True)
    (ROOT / 'runs' / 'rule_baselines.json').write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
