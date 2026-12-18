"""M2 research implementation: deterministic evidence verification.

`Research.investigate` answers one question against a frozen snapshot: does each
live fact for the scope re-derive from its stored raw source? It never writes the
ledger or invents observations; deviations are reported as gaps.
"""
from __future__ import annotations

from pathlib import Path

from .binance import recompute_window_return
from .context import live_facts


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
        rows, gaps = [], {}
        checked = 0
        for subject in scope:
            facts = [f for f in live_facts(view).values()
                     if f['subject'] == subject and f['source'] in sources]
            if not facts:
                gaps[subject] = 'missing'
                continue
            for fact in facts:
                if checked >= budget:
                    gaps[subject] = 'budget'
                    break
                checked += 1
                raw = self.raw_dir / fact['ref'].split('#', 1)[0]
                try:
                    recomputed = recompute_window_return(raw)
                except Exception as exc:
                    gaps[subject] = f'raw_unreadable: {type(exc).__name__}'
                    continue
                if str(recomputed['value']) != str(fact['value']):
                    gaps[subject] = 'recompute_mismatch'
                    continue
                rows.append(dict(fact_id=fact['id'], subject=subject, metric=fact['metric'],
                                 value=fact['value'], ref=fact['ref'], verified=True,
                                 source=fact['source'], available=fact['available']))
        return dict(status='ok' if not gaps else 'partial', scope=scope, findings=rows, gaps=gaps,
                    question=str(question), revision=view['rev'])
