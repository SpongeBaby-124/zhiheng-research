"""M2 research implementation: deterministic evidence verification.

`Research.investigate` answers one question against a frozen snapshot: does each
live fact for the scope re-derive from its stored raw source? It never writes the
ledger or invents observations; deviations are reported as gaps.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path

from .binance import recompute_window_return
from .context import live_facts


def _safe_raw_path(raw_dir: Path, ref: str) -> Path:
    """解析 raw 引用并防止绝对路径或 `..` 路径穿越逃逸出 raw_dir。"""
    rel = (ref or '').split('#', 1)[0]
    p = Path(rel)
    if p.is_absolute():
        raise ValueError('absolute raw path forbidden')
    base = Path(raw_dir).resolve()
    target = (base / p).resolve()
    if not target.is_relative_to(base):
        raise ValueError('raw path escapes raw_dir')
    return target


class SnapshotResearch:
    def __init__(self, log, raw_dir):
        self.log = log
        self.raw_dir = Path(raw_dir)

    def investigate(self, *, question, scope, snapshot_ref=None, allowed_sources=None, budget=20):
        view = self.log.view(snapshot_ref)
        cfg = view.get('cfg') or {}
        if not cfg:
            return dict(status='unavailable', scope=list(scope), findings=[], gaps={'mandate': 'missing'})
        scope = list(scope)
        sources = set(allowed_sources or cfg.get('sources') or [])
        main_metric = cfg.get('metric')
        rows, gaps = [], {}
        checked = 0
        for subject in scope:
            # 仅核验可从 klines 原始留痕复算的主指标事实，避免非 kline 新闻/特征误报 raw_unreadable
            facts = [f for f in live_facts(view).values()
                     if f['subject'] == subject and f['source'] in sources
                     and (not main_metric or f.get('metric') == main_metric)]
            if not facts:
                gaps[subject] = 'missing'
                continue
            for fact in facts:
                if checked >= budget:
                    gaps[subject] = 'budget'
                    break
                checked += 1
                try:
                    raw = _safe_raw_path(self.raw_dir, fact['ref'])
                    recomputed = recompute_window_return(raw)
                except Exception as exc:
                    gaps[subject] = f'raw_unreadable: {type(exc).__name__}'
                    continue
                try:
                    same = Decimal(str(recomputed['value'])) == Decimal(str(fact['value']))
                except InvalidOperation:
                    same = str(recomputed['value']) == str(fact['value'])
                if not same:
                    gaps[subject] = 'recompute_mismatch'
                    continue
                rows.append(dict(fact_id=fact['id'], subject=subject, metric=fact['metric'],
                                 value=fact['value'], ref=fact['ref'], verified=True,
                                 source=fact['source'], available=fact['available']))
        return dict(status='ok' if not gaps else 'partial', scope=scope, findings=rows, gaps=gaps,
                    question=str(question), revision=view['rev'])
