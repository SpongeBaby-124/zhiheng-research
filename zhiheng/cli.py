"""Command line for the zhiheng research engine (M1 offline + M2/M3 production)."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from .context import compare, live_facts
from .contracts import encode
from .ledger import Ledger
from .runner import (cst, load_config, result_json, run_once, summary_text,
                     verify_ledger)


def _print(obj):
    print(encode(obj))


def cmd_run(args):
    cfg = load_config(args.config)
    db = args.db or cfg.get('db')
    if not db:
        raise SystemExit('missing --db (or "db" in config)')
    raw_dir = args.raw_dir or cfg.get('raw_dir')
    result = run_once(config=cfg, db=db, raw_dir=raw_dir, fetch=not args.no_fetch)
    if args.json:
        print(result_json(result))
        return
    weekly = args.weekly_digest and datetime.now(timezone(timedelta(hours=8))).weekday() == 0
    if args.always or result['changed'] or weekly:
        print(summary_text(result))


def cmd_status(args):
    log = Ledger(args.db)
    try:
        view = log.view()
        plans = view['plans']
        plan = plans[-1] if plans else None
        out = dict(metric=(view['cfg'] or {}).get('metric'), sources=(view['cfg'] or {}).get('sources'),
                   universe=len((view['cfg'] or {}).get('universe') or []), tick=view['tick'],
                   as_of_cst=cst(view['tick']), revision=view['rev'],
                   plans_total=len(plans), jobs={k: j['state'] for k, j in view['jobs'].items()},
                   review_at_cst=cst(view['review_at']) if view['review_at'] else None,
                   plan=plan)
        if args.json:
            _print(out)
        else:
            print(f"mandate: {out['metric']} · universe {out['universe']} · sources {out['sources']}")
            print(f"as_of {out['as_of_cst']} CST · rev {out['revision']} · plans {out['plans_total']}")
            print(f"review_at {out['review_at_cst'] or '-'} · jobs {out['jobs'] or 'none'}")
            if plan:
                top = ", ".join(f"{r['subject']} {float(r['value']) * 100:+.2f}%" for r in plan['ranked'][:3])
                print(f"plan: {plan['status']} · selected {plan.get('selected')} · top {top}")
    finally:
        log.close()


def cmd_facts(args):
    log = Ledger(args.db)
    try:
        view = log.view()
        rows = list(live_facts(view).values()) if not args.all else list(view['facts'].values())
        for f in sorted(rows, key=lambda x: (x['subject'], x['metric'], x['available'])):
            print(f"{f['id']}  {f['subject']}  {f['metric']}={f['value']}  "
                  f"avail {cst(f['available'])}  exp {cst(f['expires']) if f['expires'] else '-'}  "
                  f"repl {f['replaces'] or '-'}  ref {f['ref']}")
        print(f"-- {len(rows)} facts")
    finally:
        log.close()


def cmd_trace(args):
    log = Ledger(args.db)
    try:
        for row in log.events(args.revision):
            print(encode(row))
    finally:
        log.close()


def cmd_replay(args):
    log = Ledger(args.db)
    try:
        view = log.view(args.revision)
        if not view['cfg']:
            raise SystemExit('no mandate at requested revision')
        _print(dict(revision=view['rev'], as_of=view['tick'], result=compare(view)))
    finally:
        log.close()


def cmd_verify(args):
    raw_dir = args.raw_dir or Path(args.db).parent / 'raw'
    out = verify_ledger(args.db, raw_dir=raw_dir, revision=args.revision)
    if args.json:
        _print(out)
    else:
        print(f"verify: checked {out['checked']} live facts · ok={out['ok']}")
        for row in out['mismatches']:
            print(f"  MISMATCH {row['fact']} stored={row['stored']} recomputed={row['recomputed']}")
    if not out['ok']:
        raise SystemExit(1)


def cmd_diff(args):
    log = Ledger(args.db)
    try:
        plans = log.view()['plans']
        if len(plans) < 2:
            print('need at least two plans to diff')
            return
        a, b = plans[-2], plans[-1]
        fields = ('status', 'selected', 'ties', 'gaps', 'ranked')
        diff = {k: {'from': a.get(k), 'to': b.get(k)} for k in fields if a.get(k) != b.get(k)}
        _print(dict(older=a.get('snapshot'), newer=b.get('snapshot'), changed=bool(diff), diff=diff))
    finally:
        log.close()


def cmd_advance(args):
    log = Ledger(args.db)
    try:
        view = log.view()
        if not view['cfg']:
            raise SystemExit('no mandate in ledger; run or open a mandate first')
        target = int(args.tick)
        # 与 ResearchEngine.advance 同口径：时钟只能单调前进
        if target < view['tick']:
            raise SystemExit(f"clock must be monotone: {target} < {view['tick']}")
        if target == view['tick']:
            print(f"tick unchanged at {target}")
            return
        before = set(live_facts(view))
        after = set(live_facts(dict(view, tick=target)))
        material = before != after or (view['review_at'] is not None and target >= view['review_at'])
        log.add('CLOCK' if material else 'IDLE_CLOCK', {'tick': target})
        print(f"tick {view['tick']} -> {target}; live facts may now expire (run planner via script)")
    finally:
        log.close()


def _main(argv=None):
    p = argparse.ArgumentParser(prog='zh', description='知衡 research engine CLI')
    sub = p.add_subparsers(dest='cmd', required=True)

    r = sub.add_parser('run', help='fetch closed data, advance clock, run one research round')
    r.add_argument('--config', required=True)
    r.add_argument('--db')
    r.add_argument('--raw-dir')
    r.add_argument('--json', action='store_true')
    r.add_argument('--no-fetch', action='store_true')
    r.add_argument('--always', action='store_true', help='print summary even if unchanged')
    r.add_argument('--weekly-digest', action='store_true', help='also print on Mondays')
    r.set_defaults(func=cmd_run)

    s = sub.add_parser('status', help='latest plan and mandate')
    s.add_argument('--db', required=True); s.add_argument('--json', action='store_true')
    s.set_defaults(func=cmd_status)

    f = sub.add_parser('facts', help='list facts (live by default)')
    f.add_argument('--db', required=True); f.add_argument('--all', action='store_true')
    f.set_defaults(func=cmd_facts)

    t = sub.add_parser('trace', help='print ledger events as JSON lines')
    t.add_argument('--db', required=True); t.add_argument('--revision', type=int)
    t.set_defaults(func=cmd_trace)

    rp = sub.add_parser('replay', help='recompute a historical snapshot')
    rp.add_argument('--db', required=True); rp.add_argument('--revision', type=int)
    rp.set_defaults(func=cmd_replay)

    v = sub.add_parser('verify', help='recompute live facts from stored raw responses')
    v.add_argument('--db', required=True); v.add_argument('--raw-dir')
    v.add_argument('--revision', type=int); v.add_argument('--json', action='store_true')
    v.set_defaults(func=cmd_verify)

    d = sub.add_parser('diff', help='diff the last two plans')
    d.add_argument('--db', required=True)
    d.set_defaults(func=cmd_diff)

    a = sub.add_parser('advance', help='manually submit a clock tick')
    a.add_argument('--db', required=True); a.add_argument('--tick', type=int, required=True)
    a.set_defaults(func=cmd_advance)

    args = p.parse_args(argv)
    args.func(args)


def main():
    _main()


if __name__ == '__main__':
    main()
