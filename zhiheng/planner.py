"""Deterministic production planner: no model, no judgment beyond the mandate.

It only asks for evidence where the snapshot has a gap, then publishes the
program's ranking. The program - not the model - decides numbers and winners.
"""
from __future__ import annotations

from .contracts import Decision, Target, Ticket


class PolicyPlanner:
    def __init__(self, *, review_hours=24, max_add=8):
        if review_hours <= 0 or not 1 <= max_add <= 16:
            raise ValueError('invalid policy configuration')
        self.review_hours = int(review_hours)
        self.max_add = int(max_add)

    async def __call__(self, ctx):
        ranking = ctx.get('ranking') or {}
        gaps = ranking.get('gaps') or {}
        jobs = ctx.get('jobs') or []
        job_by_key = {j['key']: j for j in jobs}
        pending = [j for j in jobs if j['state'] in ('queued', 'running', 'cancelling')]
        active_subjects = {j.get('subject') for j in pending}
        archived = bool(ctx.get('archived_jobs'))
        tick_now = int(ctx.get('as_of', 0))
        add = []
        for subject, gap in sorted(gaps.items()):
            conflict = gap == 'conflict'
            base = f"{'chk' if conflict else 'mkt'}-{subject}".replace('/', '_')[:60]
            prev = job_by_key.get(base)
            if prev is None and not archived:
                key = base
            elif prev is not None and prev['state'] in ('queued', 'running', 'cancelling'):
                continue
            else:
                # 旧工单已终态（或被归档看不到）：带上当前 tick 派新单，避免 key 永久冲突
                key = f"{base[:48]}-t{tick_now}"
                if key in job_by_key or subject in active_subjects:
                    continue
            add.append(Ticket(
                key, 'coverage' if conflict else 'market', subject,
                f"补齐 {subject} 在最新快照中的可比较观测（缺口：{gap}）",
                "返回带来源、可复算时间窗的事实，或明确失败原因"))
            if len(add) >= self.max_add:
                break
        if add:
            return Decision('work', f"排名存在 {len(gaps)} 个缺口，先补证再发布。", add=add)
        if pending:
            return Decision('wait', "等待在途工作票返回。")
        as_of = int(ctx.get('as_of', 0))
        sel = ranking.get('selected')
        top = (ranking.get('ranked') or [{}])[0] if sel else {}
        target = [Target(sel, 1.0)] if sel else []
        return Decision('publish', f"比较口径完整；{self.review_hours} 小时后复核或新事实到达时复核。",
                        review_at=as_of + self.review_hours, target=target,
                        why_better=f"按 mandate 的 metric 排名，{sel} 当前最高；持有它优于持有其余标的。",
                        evidence=list(top.get('evidence') or []),
                        rejudge_if="新事实到达或到复核时刻")
