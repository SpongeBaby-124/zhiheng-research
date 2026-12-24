"""Build the plan-layer experiment set (bench_plan/).

Three stages per decision date, from the engine's real contract (mandate / Fact /
Ticket / Decision):

  s0_empty     no facts at all         -> planner must ask for evidence (work), not publish
  s1_partial   facts for part of pool   -> must ask only for the missing subjects, not publish
  s2_full      facts for all subjects   -> must publish; selected = argmax metric (ties -> a..z)

Edges:
  s1_conflict  one subject has two live facts with different values -> coverage ticket, no publish
  s1_stale     one fact is expired (tick >= expires) -> treated as missing -> market ticket

Expected outputs are produced by the engine's own `context.compare()` on the same ledger view,
so the labels cannot drift from the implementation.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from zhiheng.context import compare, live_facts
from zhiheng.contracts import Fact
from zhiheng.engine import ResearchEngine
from zhiheng.ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
EVAL = ROOT.parent / 'data' / 'eval'
OUT = ROOT / 'bench_plan'
METRIC = 'ret7d_closed'
SOURCE = 'binance-spot-public'
QUANT = Decimal('0.00000001')

DATES = ['2024-01-10', '2024-04-10', '2024-07-10', '2024-10-09', '2025-01-08',
         '2025-04-09', '2025-07-09', '2025-10-08', '2026-01-07', '2026-04-08',
         '2026-07-08', '2026-10-07', '2026-11-04', '2026-12-02']


def day_index(s: str) -> int:
    return int(datetime.strptime(s, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()) // 86400


def load_closes(symbols):
    closes = {}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    boundary = (now_ms // 86400000) * 86400000
    for sym in symbols:
        p = EVAL / f'klines-{sym}.json'
        if not p.exists():
            continue
        rows = json.loads(p.read_text(encoding='utf-8'))['rows']
        # 过滤未收盘当日 K 线，避免盘中价污染基准
        closes[sym] = {int(r[0]) // 86400000: r[4] for r in rows if int(r[6]) < boundary}
    return closes


def fact_for(sym, d, close7, close_d):
    value = (Decimal(close_d) / Decimal(close7) - 1).quantize(QUANT)
    day = datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')
    avail = (d + 1) * 24
    end_ms = (d + 1) * 86400000 - 1
    return dict(id=f'ret7d:{sym}:{day}', subject=sym, metric=METRIC, value=format(value, 'f'),
                source=SOURCE, ref=f'klines/{sym}-1d-{end_ms}.json#close',
                available=avail, expires=avail + 72, replaces=None)


def expected(mandate, facts, tick):
    """Run the real engine over the same facts to get authoritative expectations."""
    log = Ledger()
    try:
        eng = ResearchEngine(log, lambda ctx: None, {}, context_bytes=1_000_000)
        eng.open(universe=mandate['universe'], metric=mandate['metric'], sources=mandate['sources'], tick=tick)
        for f in facts:
            eng.ingest(Fact(f['id'], f['subject'], f['metric'], f['value'], f['source'], f['ref'],
                            f['available'], f['expires'], f['replaces']))
        c = compare(log.view())
        live = live_facts(log.view())
        return c, live
    finally:
        log.close()


def build():
    cfg = json.loads((ROOT / 'configs' / 'binance-spot-7d.json').read_text(encoding='utf-8'))
    symbols = cfg['universe']
    closes = load_closes(symbols)
    items = []
    actual_dates = []
    for ds in DATES:
        d = day_index(ds)
        universe = sorted(s for s in symbols if s in closes and d in closes[s] and d - 7 in closes[s])
        if len(universe) < 5:
            continue
        actual_dates.append(ds)
        mandate = dict(universe=universe, metric=METRIC, sources=[SOURCE])
        tick = (d + 1) * 24
        facts = [fact_for(s, d, closes[s][d - 7], closes[s][d]) for s in universe]
        by = {f['subject']: f for f in facts}

        def item(stage, fs, note):
            c, live = expected(mandate, fs, tick)
            gaps = c['gaps']
            exp = dict(action='publish' if not gaps else 'work', status=c['status'],
                       selected=c['selected'], backup=(c['ranked'][1]['subject'] if len(c['ranked']) > 1 else None),
                       ranked=[r['subject'] for r in c['ranked']], gaps=gaps,
                       ticket_subjects=sorted(gaps), ticket_skills={s: ('coverage' if g == 'conflict' else 'market')
                                                                       for s, g in gaps.items()})
            return dict(id=f'{ds}|{stage}', date=ds, stage=stage, tick=tick, mandate=mandate,
                        facts=fs, expect=exp, note=note)

        items.append(item('s0_empty', [], 'no facts: ask for evidence, must not publish'))
        k = max(1, len(universe) // 2)
        part = [by[s] for s in universe[:k]]           # first half present, second half missing
        items.append(item('s1_partial', part, f'{k}/{len(universe)} facts present; missing must be requested'))
        items.append(item('s2_full', facts, 'full coverage: publish top1 metric'))

        if len(universe) >= 6:
            conf = dict(by[universe[1]]); conf['id'] = conf['id'] + ':alt'
            conf['value'] = format((Decimal(by[universe[1]]['value']) + Decimal('0.005')).quantize(QUANT), 'f')
            conf['ref'] = conf['ref'].replace('#close', '#close-alt')
            items.append(item('s1_conflict', facts + [conf], 'two live values for one subject'))
            stale = dict(by[universe[2]]); stale['available'] = tick - 48; stale['expires'] = tick
            fs = [stale if f['subject'] == universe[2] else f for f in facts]
            items.append(item('s1_stale', fs, 'one fact expired at tick'))
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / 'items.jsonl').open('w', encoding='utf-8') as fh:
        for it in items:
            fh.write(json.dumps(it, ensure_ascii=False) + '\n')
    stages = {}
    for it in items:
        stages[it['stage']] = stages.get(it['stage'], 0) + 1
    manifest = dict(name='zhiheng-plan-stage-bench', version=1, items=len(items), stages=stages,
                    dates=actual_dates, built_at=datetime.now(timezone.utc).isoformat(),
                    metric=METRIC, source=SOURCE,
                    contract=dict(stage_item='mandate + facts + tick -> planner Decision',
                                  expected='computed by engine context.compare on the same ledger view'),
                    files=dict(items='items.jsonl'))
    (OUT / 'manifest.json').write_text(json.dumps(manifest, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(manifest, indent=1, ensure_ascii=False))
    return items


if __name__ == '__main__':
    build()
