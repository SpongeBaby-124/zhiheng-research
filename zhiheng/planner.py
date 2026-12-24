"""Deterministic production planner: no model, no judgment beyond the mandate.

It only asks for evidence where the snapshot has a gap, then publishes the
program's ranking. The program - not the model - decides numbers and winners.
"""
from __future__ import annotations

import re

from .contracts import Decision, Target, Ticket

_BAD_KEY_CHARS = re.compile(r'[^A-Za-z0-9_.-]+')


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
        rev_now = int(ctx.get('revision', 0))
        add = []
        used_keys = set(job_by_key)
        for subject, gap in sorted(gaps.items()):
            conflict = gap == 'conflict'
            safe_sub = _BAD_KEY_CHARS.sub('_', subject).strip('_') or 'sub'
            base = f"{'chk' if conflict else 'mkt'}-{safe_sub}"[:60]
            prev = job_by_key.get(base)
            if prev is None and not archived:
                key = base
            elif prev is not None and prev['state'] in ('queued', 'running', 'cancelling'):
                continue
            elif subject in active_subjects:
                continue
            else:
                # 若本 tick 已对同 subject 尝试过且终态失败（blocked），不再同 tick 死循环重复派单
                suffix_tick = f"-t{tick_now}"
                if any(j.get('subject') == subject and j['key'].endswith(suffix_tick)
                       and j['state'] in ('blocked', 'done', 'cancelled') for j in jobs):
                    continue
                # 归档场景追加 revision 防止撞上已被归档踢出视野的历史 key
                tail = f"-r{rev_now}-t{tick_now}" if archived else suffix_tick
                key = f"{base[:max(1, 60 - len(tail))]}{tail}"
                if key in used_keys:
                    continue
            used_keys.add(key)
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
        ranked = ranking.get('ranked') or []
        if gaps or not sel:
            # 缺口无法在当前 tick 补齐（工单均已失败）：有账户时绝不误清仓，保持 wait 等待下次复核
            if ctx.get('account') is not None:
                return Decision('wait', f"存在未解决缺口（{len(gaps)} 项）且补证未果，维持现仓等待后续复核。",
                                review_at=as_of + self.review_hours)
            return Decision('publish', f"存在未解决缺口（{len(gaps)} 项），发布 undetermined 研究结论；{self.review_hours} 小时后复核。",
                            review_at=as_of + self.review_hours, target=[],
                            why_better='', evidence=[], rejudge_if="缺口补齐或到复核时刻")
        top = next((r for r in ranked if r.get('subject') == sel), ranked[0] if ranked else {})
        target = [Target(sel, 1.0)]
        return Decision('publish', f"比较口径完整；{self.review_hours} 小时后复核或新事实到达时复核。",
                        review_at=as_of + self.review_hours, target=target,
                        why_better=f"按 mandate 的 metric 排名，{sel} 当前最高；持有它优于持有其余标的。",
                        evidence=list(top.get('evidence') or []),
                        rejudge_if="新事实到达或到复核时刻")
