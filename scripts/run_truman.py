"""跑一轮楚门的股市回测（AI planner + 干预 + 匿名化），日志落 runs/truman_round<N>_<ts>/。

用法: python scripts/run_truman.py --days 60 --model deepseek-v4.1-flash --out-tag round1 \
        [--scenario scenarios/round1.json] [--start 2025-06-04]
"""
import argparse, asyncio, json, os, sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from zhiheng.simworld import load_closes, build_world, run_world
from zhiheng.llm import make_agent, make_worker
from zhiheng.contracts import Decision
from zhiheng.providers import PLANNER_INSTRUCTIONS, load_prompt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=60)
    ap.add_argument('--model', default='deepseek-v4.1-flash')
    ap.add_argument('--base-url', default=None)
    ap.add_argument('--scenario', default='scenarios/round1.json')
    ap.add_argument('--out-tag', default='round1')
    ap.add_argument('--start', default='2025-06-04')
    ap.add_argument('--days-start', type=int, default=0)
    ap.add_argument('--budget', type=int, default=400_000)
    ap.add_argument('--no-worker', action='store_true', help='disable the generic disclosure worker')
    ap.add_argument('--prompt', default=None, help='zhiheng/prompts/<name>.txt name')
    ap.add_argument('--review-every', type=int, default=0, help='only decide every N days; other days auto wait (0=off)')
    ap.add_argument('--init-cash', type=float, default=1000.0)
    a = ap.parse_args()

    uni = list(json.loads((ROOT / 'configs/binance-spot-7d.json').read_text(encoding='utf-8'))['universe'])
    closes = load_closes(uni)
    scen = json.loads((ROOT / a.scenario).read_text(encoding='utf-8')) if a.scenario and Path(a.scenario).exists() else {}
    start = int(datetime.strptime(a.start, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()) // 86400
    start_day = start + a.days_start   # 实际起跑日，--review-every 的复核节奏以它为基准
    world, meta, closes, uni = build_world(closes, uni, scen, seed=11)
    event_days = set()
    for k in ('price_paths', 'fake_coins'):
        for it in scen.get(k) or []:
            if it.get('day') is not None: event_days.add(int(it['day']))
    for it in scen.get('events') or []:
        if it.get('day') is not None: event_days.add(int(it['day']))
    instr = load_prompt(a.prompt) if a.prompt else PLANNER_INSTRUCTIONS
    agent = make_agent(a.model, base_url=a.base_url, instructions=instr)
    worker = None if a.no_worker else make_worker(a.model, base_url=a.base_url)

    async def planner(ctx):
        if a.review_every and a.review_every > 1:
            tick = ctx.get('as_of') or 0
            day = tick // 24 - 1
            off_schedule = (day - start_day) % a.review_every != 0
            if off_schedule and day not in event_days:
                return Decision('wait', f'非复核日（每 {a.review_every} 天复核一次，且无重大事件），维持实际持仓不动')
            if day in event_days:
                ctx = dict(ctx); ctx['wake_reason'] = f'重大事件日（day {day}，场景预设路径起点）提前唤醒复核'
        return (await agent.run(json.dumps(ctx, ensure_ascii=False, sort_keys=True))).output

    ld = ROOT / 'runs' / f'truman_{a.out_tag}_{datetime.now().strftime("%Y%m%d_%H%M%S")}'
    ld.mkdir(parents=True, exist_ok=True); (ld / 'prompt.txt').write_text(instr, encoding='utf-8')
    out = asyncio.run(run_world(closes, start_day, a.days, scenario=scen, world=world,
                                planner=planner, timeout=420, log_dir=ld, budget=a.budget, worker=worker,
                                init_cash=a.init_cash))
    (ld / 'interventions.json').write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding='utf-8')
    try:  # two ablations: fixed picks -> weight ability; equal weights -> selection ability (ledger-only)
        import ablation_report
        rep = ablation_report.build_report(ld)
        (ld / 'ablation.json').write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding='utf-8')
        out['ablation'] = dict(weight_diff=rep['weight_ability']['diff'],
                               selection_diff=rep['selection_ability']['diff'])
    except Exception as e:
        print('ablation skipped:', e)
    try:  # per-symbol audit: prev weight -> target -> cited facts -> rejudge_if
        import decision_audit
        rows = decision_audit.audit(ld)
        (ld / 'decision_audit.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in rows), encoding='utf-8')
    except Exception as e:
        print('audit skipped:', e)
    print(json.dumps(dict(ld=str(ld), **out['summary'], **({'ablation': out['ablation']} if 'ablation' in out else {})),
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
