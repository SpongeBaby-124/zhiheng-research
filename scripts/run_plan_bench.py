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


def score(item, decision: Decision, cmp: dict, engine_ok: bool):
    exp = item['expect']
    gaps = exp['gaps']
    out = dict(id=item['id'], stage=item['stage'], expect_action=exp['action'],
               action=decision.action, passed=False, issues=[])
    if not engine_ok:
        out['issues'].append('engine_reject')
    if decision.action != exp['action']:
        out['issues'].append(f"action {decision.action} != {exp['action']}")
    if exp['action'] == 'publish':
        if cmp.get('selected') != exp['selected'] or cmp.get('status') != exp['status']:
            out['issues'].append('compare_mismatch')
        if decision.add:
            out['issues'].append('tickets_on_publish')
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


async def run(items, planner, budget=1_000_000):
    async def noop(ticket, report):
        return None
    rows = []
    for item in items:
        log = Ledger()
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
        decision = await planner(ctx)
        engine_ok = True
        try:
            engine._check(decision, view)
        except Exception as exc:  # planner produced something the engine would reject
            engine_ok = f'{type(exc).__name__}: {str(exc)[:200]}'
        row = score(item, decision, compare(view), engine_ok)
        row['decision'] = asdict(decision)
        rows.append(row)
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
    items = [json.loads(l) for l in (ROOT / a.items).read_text(encoding='utf-8').splitlines() if l.strip()]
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
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding='utf-8')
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
