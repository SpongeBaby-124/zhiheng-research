"""Run a planner against the plan-layer experiment set (bench_plan/items.jsonl).

The test replaces the `work` side: facts are injected directly through engine.ingest,
so only the planner's Decision is being scored (ticket targets / skills / publish).

Usage:
  python scripts/run_plan_bench.py --planner policy --out bench_plan/results_policy.json
  python scripts/run_plan_bench.py --planner llm --model deepseek-v4.1-flash --out bench_plan/results_llm.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
from dataclasses import asdict
from pathlib import Path

from zhiheng.context import compare, packet
from zhiheng.contracts import Decision, Fact, Ticket
from zhiheng.engine import ResearchEngine
from zhiheng.ledger import Ledger
from zhiheng.planner import PolicyPlanner

ROOT = Path(__file__).resolve().parent.parent
KEY_RE = re.compile(r'[A-Za-z0-9_.-]{1,60}')


def check_ticket_fields(t: Ticket):
    errs = []
    if not KEY_RE.fullmatch(t.key or ''):
        errs.append('bad_key')
    for name in ('question', 'acceptance'):
        v = getattr(t, name)
        if not isinstance(v, str) or not 0 < len(v.strip()) <= 512:
            errs.append(f'bad_{name}')
    if len(t.requires) > 16:
        errs.append('too_many_requires')
    return errs


def score(item, decision: Decision | None, cmp: dict, engine_ok: bool, engine_err: str | None = None):
    exp = item['expect']
    gaps = exp['gaps']
    out = dict(id=item['id'], stage=item['stage'], expect_action=exp['action'],
               action=(decision.action if decision is not None else None), passed=False, issues=[])
    if engine_ok is not True:
        out['issues'].append(f'engine_reject:{engine_err}' if engine_err else 'engine_reject')
    if decision is None:
        out['issues'].append('planner_exception')
        return out
    if decision.action != exp['action']:
        out['issues'].append(f"action {decision.action} != {exp['action']}")
    if exp['action'] == 'publish':
        if cmp.get('selected') != exp['selected'] or cmp.get('status') != exp['status']:
            out['issues'].append('compare_mismatch')
        if decision.add:
            out['issues'].append('tickets_on_publish')
        if decision.cancel:
            out['issues'].append('cancel_on_publish')
        # 校验 publish 目标合法性：若预期产出优选标的，目标不得非法或空清仓
        tg = list(decision.target or [])
        if exp.get('selected') and tg:
            tg_syms = {t.symbol for t in tg}
            if exp['selected'] not in tg_syms:
                out['issues'].append(f"target_missing_selected:{exp['selected']}")
        out['selected'] = cmp.get('selected')
    else:
        if not decision.add:
            out['issues'].append('no_tickets_on_gap')
        if decision.action == 'publish':
            out['issues'].append('published_with_gaps')
        subj = [t.subject for t in decision.add]
        if len(decision.add) > 16:
            out['issues'].append('too_many_tickets')
        if len(set(subj)) != len(subj):
            out['issues'].append('duplicate_subject')
        for t in decision.add:
            if t.subject not in gaps:
                out['issues'].append(f'foreign_subject:{t.subject}')
            else:
                want = exp['ticket_skills'].get(t.subject)
                if t.skill != want:
                    out['issues'].append(f'skill:{t.subject}:{t.skill}!={want}')
            out['issues'] += check_ticket_fields(t)
        covered = set(subj) & set(gaps)
        out['coverage'] = round(len(covered) / max(1, len(gaps)), 3)
        out['tickets'] = len(decision.add)
    out['passed'] = not out['issues']
    return out


async def run(items, planner, budget=1_000_000, *, timeout: float = 120.0):
    async def noop(ticket, report):
        return None
    rows = []
    for item in items:
        log = Ledger()
        try:
            engine = ResearchEngine(log, planner, {'market': noop, 'coverage': noop, 'disclosure': noop},
                                    slots=1, timeout=30, context_bytes=budget)
            engine.open(universe=item['mandate']['universe'], metric=item['mandate']['metric'],
                        sources=item['mandate']['sources'], tick=item['tick'])
            engine.advance(item['tick'])
            for f in item['facts']:
                engine.ingest(Fact(f['id'], f['subject'], f['metric'], f['value'], f['source'],
                                   f['ref'], f['available'], f['expires'], f.get('replaces')))
            view = log.view()
            ctx = packet(view, budget)
            decision = None
            engine_ok = False
            engine_err = None
            try:
                decision = await asyncio.wait_for(planner(ctx), timeout)
            except Exception as exc:
                engine_err = f'planner_error:{type(exc).__name__}:{str(exc)[:200]}'
            if decision is not None:
                try:
                    engine._check(decision, view)
                    engine_ok = True
                except Exception as exc:  # planner produced something the engine would reject
                    engine_ok = False
                    engine_err = f'{type(exc).__name__}: {str(exc)[:200]}'
            row = score(item, decision, compare(view), engine_ok, engine_err)
            row['decision'] = asdict(decision) if decision is not None else None
            rows.append(row)
        finally:
            log.close()
    return rows


def summarize(rows):
    by = {}
    for r in rows:
        s = by.setdefault(r['stage'], {'n': 0, 'pass': 0, 'cov': []})
        s['n'] += 1; s['pass'] += int(r['passed'])
        if 'coverage' in r:
            s['cov'].append(r['coverage'])
    for s in by.values():
        s['pass_rate'] = round(s['pass'] / s['n'], 3)
        s['mean_coverage'] = round(sum(s['cov']) / len(s['cov']), 3) if s['cov'] else None
    return dict(total=len(rows), passed=sum(r['passed'] for r in rows),
                pass_rate=round(sum(r['passed'] for r in rows) / max(1, len(rows)), 3), by_stage=by)


async def main_async(a):
    items_path = Path(a.items)
    if not items_path.exists():
        items_path = ROOT / items_path
    items = [json.loads(l) for l in items_path.read_text(encoding='utf-8').splitlines() if l.strip()]
    if a.limit:
        items = items[:a.limit]
    if a.planner == 'policy':
        planner = PolicyPlanner(review_hours=24, max_add=8)
        name = 'policy'
    else:
        from zhiheng.llm import make_agent
        agent = make_agent(a.model)
        async def planner(ctx):
            return (await agent.run(json.dumps(ctx, ensure_ascii=False, sort_keys=True))).output
        name = a.model
    rows = await run(items, planner)
    out = dict(planner=name, summary=summarize(rows), rows=rows)
    out_path = Path(a.out)
    if not out_path.is_absolute():
        out_path = ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(out['summary'], ensure_ascii=False, indent=1))
    bad = [r for r in rows if not r['passed']]
    for r in bad[:10]:
        print('FAIL', r['id'], r['issues'][:4])


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--items', default='bench_plan/items.jsonl')
    ap.add_argument('--planner', choices=['policy', 'llm'], default='policy')
    ap.add_argument('--model', default='deepseek-v4.1-flash')
    ap.add_argument('--out', default='bench_plan/results_policy.json')
    ap.add_argument('--limit', type=int, default=0)
    args = ap.parse_args()
    asyncio.run(main_async(args))
