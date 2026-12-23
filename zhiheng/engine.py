"""Single writer on one asyncio loop. Only explicitly registered finance readers can run."""
import asyncio
from dataclasses import asdict
import re
from .contracts import Decision, Fact, Ticket, SKILLS, encode
from .context import compare, live_facts, packet
from .broker import compute_orders


class ResearchEngine:
    def __init__(self, ledger, planner, readers, *, slots=3, timeout=20, context_bytes=None, lenient=False):
        self.lenient = bool(lenient)
        if not set(readers) <= SKILLS or not 1 <= slots <= 16 or timeout <= 0:
            raise ValueError('invalid local reader configuration')
        if context_bytes is None:
            from .model_budget import context_budget
            context_bytes = context_budget()['budget_bytes']
        if isinstance(context_bytes, bool) or not isinstance(context_bytes, int) or context_bytes <= 0:
            raise ValueError('invalid decision context budget')
        self.log, self.planner, self.readers = ledger, planner, dict(readers)
        self.slots, self.timeout, self.context_bytes = slots, timeout, context_bytes
        self.active = {}; self.changed = asyncio.Event(); self.planning = asyncio.Lock(); self.running = False

    def open(self, *, universe, metric, sources, tick=0):
        if self.log.view()['cfg']: raise ValueError('mandate already exists')
        if (not isinstance(metric,str) or not metric.strip() or not universe or not sources or
                type(tick) is not int or any(not isinstance(x,str) or not x.strip() for x in [*universe,*sources])):
            raise ValueError('invalid mandate')
        cfg = dict(universe=sorted(set(universe)), metric=metric, sources=sorted(set(sources)),
                   skills=sorted(self.readers), objective='maximize_one_metric')
        self.log.add('OPEN', dict(cfg=cfg, tick=tick)); self.changed.set()

    def ingest(self, fact, *, key=None):
        s = self.log.view(); fact.validate(s['cfg']); row = asdict(fact)
        if key is not None:
            j = s['jobs'].get(key)
            if not j or j['state'] != 'running':
                self.log.add('LATE', dict(key=key, evidence=fact.id)); return False
            if j['subject'] != fact.subject: raise ValueError('wrong ticket subject')
        if fact.id in s['facts']:
            if row != s['facts'][fact.id]: raise ValueError('evidence ID collision')
            return False
        if fact.replaces:
            old = s['facts'].get(fact.replaces)
            if not old or any(old[k] != row[k] for k in ('subject','metric','source')) or fact.available < old['available']:
                raise ValueError('invalid correction lineage')
        self.log.add('FACT', row); self.changed.set(); return True

    def admit(self, subjects):
        """Host-authorized universe expansion, never callable from the planner protocol."""
        s=self.log.view(); old=s['cfg']['universe']
        if not isinstance(subjects,(list,tuple)) or not all(isinstance(x,str) and x.strip() for x in subjects):
            raise ValueError('invalid catalog update')
        universe=sorted(set(old).union(subjects))
        if universe==old: return False
        self.log.add('UNIVERSE',dict(universe=universe)); self.changed.set(); return True

    def advance(self, tick):
        s = self.log.view()
        if type(tick) is not int or tick < s['tick']: raise ValueError('clock must be monotone')
        if tick == s['tick']: return False
        before = set(live_facts(s)); s['tick'] = tick
        material = before != set(live_facts(s)) or (s['review_at'] is not None and tick >= s['review_at'])
        if material:
            self.log.add('CLOCK', {'tick':tick}); self.changed.set()
        else:
            self.log.add('IDLE_CLOCK', {'tick':tick})
        return material

    def recover(self):
        if self.running or self.active: raise RuntimeError('cannot recover active executor')
        with self.log.transaction():
            for k,j in self.log.view()['jobs'].items():
                if j['state'] in ('running','cancelling'):
                    self.log.add('STATE', dict(key=k,state='blocked' if j['state']=='running' else 'cancelled',note='interrupted; no auto-retry'))
        self.changed.set()

    def _check(self, d, s):
        if not isinstance(d,Decision) or d.action not in ('work','wait','publish') or not isinstance(d.reason,str) or not 0 < len(d.reason.strip()) <= 2000:
            raise ValueError('invalid decision')
        if d.review_at is not None and (type(d.review_at) is not int or d.review_at <= s['tick']):
            raise ValueError('review must be in the future')
        if len(d.add)+len(d.cancel) > 16 or (d.action!='work' and (d.add or d.cancel)):
            raise ValueError('invalid batch')
        keys=set(); existing=s['jobs']
        for j in d.add:
            if not isinstance(j,Ticket) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,60}', j.key): raise ValueError('invalid ticket key')
            if j.key in keys or j.key in existing: raise ValueError('duplicate ticket')
            keys.add(j.key)
            if j.subject not in s['cfg']['universe'] or j.skill not in self.readers or j.skill not in s['cfg']['skills']:
                raise ValueError('outside allowed financial capabilities')
            if not all(isinstance(x,str) and 0 < len(x.strip()) <= 512 for x in (j.question,j.acceptance,*j.requires)) or len(j.requires)>16:
                raise ValueError('invalid ticket conditions')
        if len(set(d.cancel)) != len(d.cancel) or any(k not in existing or existing[k]['state'] not in ('queued','running') for k in d.cancel):
            raise ValueError('invalid cancellation target')
        # target portfolio (plan conclusion): weights only, no quantities; orders are computed by the program
        tg = getattr(d, 'target', None) or []
        if tg:
            if d.action != 'publish': raise ValueError('target only allowed on publish')
            seen = set(); total = 0.0
            for t in tg:
                sym = getattr(t, 'symbol', None); w = getattr(t, 'weight', None)
                if sym not in s['cfg']['universe'] or sym in seen: raise ValueError('invalid target symbol')
                seen.add(sym)
                if isinstance(w, bool) or not isinstance(w, (int, float)) or not (0 <= float(w) <= 1): raise ValueError('invalid target weight')
                total += float(w)
            if total > 1.0 + 1e-9: raise ValueError('target weights exceed one')
            if not isinstance(d.why_better, str) or not 0 < len(d.why_better.strip()) <= 2000: raise ValueError('missing why_better')
        if d.action == 'publish':
            # 无论目标是否为空（含清仓），rejudge_if 与 evidence 都必须通过校验
            if not isinstance(d.rejudge_if, str) or len(d.rejudge_if) > 2000: raise ValueError('invalid rejudge_if')
            live = live_facts(s)
            if any(not isinstance(x, str) or x not in live for x in (d.evidence or [])): raise ValueError('evidence not live facts')
            if not tg:
                # 清仓：账户确有持仓时必须说明理由；无账户快照（离线研究）或本就全现金时不强制
                acct = s.get('account')
                held = any(float(q or 0) > 0 for q in ((acct or {}).get('positions') or {}).values())
                if held and (not isinstance(d.why_better, str) or not 0 < len(d.why_better.strip()) <= 2000):
                    raise ValueError('missing why_better')

    async def decide(self):
        async with self.planning:
            s = self.log.view()
            if s['handled'] >= s['wake']: return False
            ctx = packet(s, self.context_bytes)
            d = await asyncio.wait_for(self.planner(ctx), self.timeout)
            # A meaningful change while the model was thinking invalidates the complete batch.
            if self.log.view()['rev'] != s['rev']:
                self.log.add('STALE', dict(base=s['rev'])); self.changed.set(); return False
            try:
                self._check(d, s)
            except ValueError as e:
                if not self.lenient:
                    raise
                # 宽松模式（实验用）：拒绝非法决策但不中断整轮，记录 ROUND 推进 handled
                self.log.add('DIAGNOSTIC', dict(error='invalid_decision', detail=str(e)[:300]))
                self.log.add('ROUND', dict(base=s['rev'], context=ctx,
                                           decision=dict(action=getattr(d, 'action', '?'),
                                                         reason=getattr(d, 'reason', '')[:200],
                                                         rejected=str(e)[:200]),
                                           rejected=str(e)[:200]))
                self.changed.set()
                return False
            with self.log.transaction():
                for j in d.add: self.log.add('TICKET', asdict(j))
                for k in d.cancel:
                    st = 'cancelled' if s['jobs'][k]['state']=='queued' else 'cancelling'
                    self.log.add('STATE', dict(key=k,state=st))
                if d.action=='publish':
                    plan=compare(s)
                    acct = s.get('account')
                    # 只要有目标、有账户快照或排名已确定，就必须落地 target/orders；
                    # 不能因为个别标的缺数据（selected 为空）而静默丢弃决策
                    if plan.get('selected') is not None or d.target or acct is not None:
                        # 空 target = 模型显式要全现金（清仓）；不再回退到「排名第一满仓」
                        tg = [dict(symbol=t.symbol, weight=float(t.weight)) for t in (d.target or [])]
                        plan['target'] = tg
                        plan['why_better'] = getattr(d, 'why_better', '')
                        plan['evidence'] = list(getattr(d, 'evidence', []) or [])
                        plan['rejudge_if'] = getattr(d, 'rejudge_if', '')
                        if acct is not None:
                            plan['orders'] = compute_orders(tg, acct)
                            plan['account_as_of'] = acct.get('as_of')
                        else:
                            plan['orders'] = None       # no position snapshot: research view only
                    prior = s['plans'][-1] if s['plans'] else {}
                    if any(prior.get(k) != v for k, v in plan.items()):
                        self.log.add('PLAN', dict(**plan, snapshot=s['rev'], reason=d.reason))
                self.log.add('ROUND', dict(base=s['rev'],context=ctx,decision=asdict(d)))
            for k in d.cancel:
                if k in self.active: self.active[k].cancel()
            return True

    def _spawn(self):
        s=self.log.view(); evidence=live_facts(s)
        for k,j in s['jobs'].items():
            if len(self.active)>=self.slots: break
            if j['state']!='queued' or not all(r in evidence for r in j['requires']): continue
            if j['skill'] not in self.readers: raise ValueError('missing configured reader')
            self.log.add('STATE',dict(key=k,state='running'))
            task=asyncio.create_task(self._worker(k, dict(j, snapshot=s['rev'])))
            self.active[k]=task
            task.add_done_callback(lambda t,key=k: self._finish(key,t))

    async def _worker(self,k,ticket):
        # Reader sees only its ticket, not other workers' conversations or the ledger.
        def report(f): return self.ingest(f,key=k)
        await asyncio.wait_for(self.readers[ticket['skill']](ticket,report),self.timeout)

    def _finish(self,k,task):
        self.active.pop(k,None); state=self.log.view()['jobs'][k]['state']
        err=None if task.cancelled() else task.exception()
        end='cancelled' if state=='cancelling' or task.cancelled() else ('blocked' if err else 'done')
        self.log.add('STATE', dict(key=k,state=end,error_type=type(err).__name__ if err else None)); self.changed.set()

    async def run(self, *, rounds=32):
        if self.running: raise RuntimeError('one active run per mandate')
        if not self.log.view()['cfg']: raise ValueError('open a mandate first')
        if not self.readers.keys() >= set(self.log.view()['cfg']['skills']): raise ValueError('missing registered capabilities')
        self.running=True; count=0
        try:
            while True:
                self.changed.clear(); self._spawn()
                s=self.log.view()
                if s['handled'] < s['wake']:
                    if count >= rounds: raise RuntimeError('decision budget exhausted')
                    count+=1; await self.decide(); continue
                if not self.active: return self.log.view()
                await self.changed.wait()
        finally:
            pending=list(self.active.values())
            for t in pending: t.cancel()
            if pending: await asyncio.gather(*pending, return_exceptions=True)
            self.running=False
