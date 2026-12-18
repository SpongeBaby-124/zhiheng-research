"""Lossless journal, lossy prompt: deterministic numeric ranking never sees a truncated view."""
from decimal import Decimal
from hashlib import sha256
from .contracts import encode


def live_facts(s):
    known = [f for f in s['facts'].values() if f['available'] <= s['tick']]
    replaced = {f['replaces'] for f in known if f['replaces']}
    return {f['id']: f for f in known if f['id'] not in replaced and
            (f['expires'] is None or s['tick'] < f['expires'])}


def compare(s):
    cfg = s['cfg']; groups = {x: [] for x in cfg['universe']}
    for f in live_facts(s).values():
        if f['metric'] == cfg['metric']: groups[f['subject']].append(f)
    ranked, gaps = [], {}
    for subject, items in groups.items():
        vals = {Decimal(f['value']) for f in items}
        if len(vals) != 1:
            gaps[subject] = 'conflict' if vals else 'missing'
        else:
            ranked.append((vals.pop(), subject, sorted(f['id'] for f in items)))
    ranked.sort(key=lambda r: r[1]); ranked.sort(key=lambda r: r[0], reverse=True)
    winners = [r[1] for r in ranked if r[0] == ranked[0][0]]
    prior = s['plans'][-1]['selected'] if s['plans'] else None
    return dict(status='undetermined' if gaps else 'model_optimal',
                selected=None if gaps else (prior if prior in winners else winners[0]),
                ties=winners if not gaps else [], gaps=gaps,
                ranked=[dict(subject=n, value=str(v), evidence=ids) for v,n,ids in ranked])


def packet(s, budget=None):
    if budget is None:
        from .model_budget import context_budget
        budget = context_budget()['budget_bytes']
    active = live_facts(s); rows = sorted(active.values(), key=lambda f:(-f['available'],f['id']))
    ranking = compare(s)
    # Preserve all pending work, mandate and numerical verdict; never silently truncate control state.
    pending=[j for j in s['jobs'].values() if j['state'] in ('queued','running','cancelling')]
    terminal=[j for j in s['jobs'].values() if j['state'] not in ('queued','running','cancelling')]
    compact_jobs=pending + [{k:j[k] for k in ('key','skill','subject','state')} for j in terminal[-12:]]
    result = dict(protocol=1, revision=s['rev'], as_of=s['tick'], mandate=s['cfg'],
                  account=s.get('account'), world=s.get('world'), memory=s.get('memory'),
                  previous=s['plans'][-1]['selected'] if s['plans'] else None,
                  ranking=ranking, jobs=compact_jobs, archived_jobs=max(0,len(terminal)-12),
                  evidence_count=len(rows), evidence_digest=sha256(encode(rows).encode()).hexdigest(),
                  evidence=[], omitted=0)
    def size(): return len(encode(result).encode())
    result['omitted'] = len(rows)
    if size() > budget: raise ValueError('mandatory decision context exceeds byte budget; partition mandate')
    for f in rows:
        result['evidence'].append(f); result['omitted'] -= 1
        if size() > budget:
            result['evidence'].pop(); result['omitted'] += 1
            break
    return result
