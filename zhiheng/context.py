"""Lossless journal, lossy prompt: deterministic numeric ranking never sees a truncated view."""
from decimal import Decimal
from hashlib import sha256
from .contracts import encode

_NEWS_METRICS = frozenset(('news', 'macro_news', 'reddit'))


def _norm_decimal(v: Decimal) -> str:
    """将等价不同精度的 Decimal 规范为同一字符串，确保输出与收包顺序无关。"""
    if v == 0:
        return '0'
    return format(v.normalize(), 'f')


def _fact_priority(f: dict, main_metric: str | None) -> int:
    """证据打包分层优先级：主排名指标 > worker 报告 > 量价宏观特征 > 新闻/社媒。"""
    m = f.get('metric')
    if main_metric and m == main_metric:
        return 0
    if m == 'worker_report':
        return 1
    if m in _NEWS_METRICS:
        return 3
    return 2


def live_facts(s):
    known = [f for f in s['facts'].values() if f['available'] <= s['tick']]
    replaced = {f['replaces'] for f in known if f['replaces']}
    return {f['id']: f for f in known if f['id'] not in replaced and
            (f['expires'] is None or s['tick'] < f['expires'])}


def compare(s):
    cfg = s['cfg']; groups = {x: [] for x in cfg['universe']}
    for f in live_facts(s).values():
        if f['metric'] == cfg['metric'] and f['subject'] in groups:
            groups[f['subject']].append(f)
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
                ranked=[dict(subject=n, value=_norm_decimal(v), evidence=ids) for v, n, ids in ranked])


def packet(s, budget=None):
    if budget is None:
        from .model_budget import context_budget
        budget = context_budget()['budget_bytes']
    active = live_facts(s)
    main_metric = (s.get('cfg') or {}).get('metric')
    # 摘要保持按 (-available, id) 确定性口径；打包装填按分层优先级防止新闻挤掉主指标和 worker 报告
    digest_rows = sorted(active.values(), key=lambda f: (-f['available'], f['id']))
    rows = sorted(active.values(), key=lambda f: (_fact_priority(f, main_metric), -f['available'], f['id']))
    ranking = compare(s)
    # Preserve all pending work, mandate and numerical verdict; never silently truncate control state.
    pending = [j for j in s['jobs'].values() if j['state'] in ('queued', 'running', 'cancelling')]
    terminal = [j for j in s['jobs'].values() if j['state'] not in ('queued', 'running', 'cancelling')]
    compact_jobs = pending + [{k: j[k] for k in ('key', 'skill', 'subject', 'state')} for j in terminal[-12:]]
    result = dict(protocol=1, revision=s['rev'], as_of=s['tick'], mandate=s['cfg'],
                  account=s.get('account'), world=s.get('world'), memory=s.get('memory'),
                  previous=s['plans'][-1]['selected'] if s['plans'] else None,
                  ranking=ranking, jobs=compact_jobs, archived_jobs=max(0, len(terminal) - 12),
                  evidence_count=len(rows), evidence_digest=sha256(encode(digest_rows).encode()).hexdigest(),
                  evidence=[], omitted=len(rows))
    base_bytes = len(encode(result).encode())
    if base_bytes > budget:
        raise ValueError('mandatory decision context exceeds byte budget; partition mandate')
    # 增量计算字节占用（O(N)），单条超大事实跳过而非一刀切截断后续关键小事实
    cur_bytes = base_bytes
    omitted_digits = len(str(result['omitted']))
    for f in rows:
        item_bytes = len(encode(f).encode()) + (1 if result['evidence'] else 0)
        new_omitted = result['omitted'] - 1
        delta_digits = len(str(new_omitted)) - omitted_digits
        if cur_bytes + item_bytes + delta_digits <= budget:
            result['evidence'].append(f)
            result['omitted'] = new_omitted
            cur_bytes += item_bytes + delta_digits
            omitted_digits = len(str(new_omitted))
    return result
