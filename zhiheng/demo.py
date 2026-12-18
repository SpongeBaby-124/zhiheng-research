"""Deterministic offline rehearsal. Events are synchronization barriers, not wall-time assumptions."""
import argparse
import asyncio
from .context import compare
from .contracts import Decision, Fact, Ticket, encode
from .engine import ResearchEngine
from .ledger import Ledger


class Rehearsal:
    def __init__(self):
        self.started={k:asyncio.Event() for k in 'ABC'}
        self.cancelled=asyncio.Event(); self.late_accepted=None

    async def planner(self,c):
        states={j['key']:j['state'] for j in c['jobs']}
        if not states:
            return Decision('work','Compare two fictional securities; independently verify publication.',[
                Ticket('A','disclosure','X','Read original release','Dated disclosure'),
                Ticket('B','market','Y','Read comparable value','Same-window source value'),
                Ticket('C','coverage','X','Find independent publication','Independent reference')])
        if 'report-X' in {r for x in c['ranking']['ranked'] for r in x['evidence']} and states['C'] in ('queued','running'):
            return Decision('work','Original release resolves coverage gap; keep the independent price comparison.',cancel=['C'])
        if any(v in ('queued','running','cancelling') for v in states.values()):
            return Decision('wait','Await outstanding financial evidence.')
        return Decision('publish','Publish deterministically checked ranking.',review_at=c['as_of']+30)

    async def reader(self,j,report):
        k=j['key']; self.started[k].set()
        if k=='A':
            await self.started['B'].wait(); await self.started['C'].wait()
            report(Fact('report-X','X','example','6','fixture','fixture:original',0))
            await self.cancelled.wait()  # planner must wake before A is finished
        elif k=='B':
            await self.cancelled.wait()
            report(Fact('report-Y','Y','example','8','fixture','fixture:market',0))
        else:
            try: await asyncio.Event().wait()
            finally:
                self.late_accepted=report(Fact('late','X','example','99','fixture','fixture:stale-task',0))
                self.cancelled.set()


async def demo(log):
    r=Rehearsal(); e=ResearchEngine(log,r.planner,{n:r.reader for n in ('coverage','market','disclosure')})
    e.open(universe=['X','Y'],metric='example',sources=['fixture'])
    s=await e.run()
    return {'mode':'offline_fixture','jobs':{k:j['state'] for k,j in s['jobs'].items()},'late_accepted':r.late_accepted,
            'rounds':sum(v['kind']=='ROUND' for v in log.events()), 'published':len(s['plans']), 'plan':s['plans'][-1]}


def main():
    p=argparse.ArgumentParser(); p.add_argument('action',choices=('demo','trace','replay')); p.add_argument('--db', default=':memory:'); p.add_argument('--revision',type=int)
    a=p.parse_args(); log=Ledger(a.db)
    try:
        if a.action=='demo': print(encode(asyncio.run(demo(log))))
        elif a.action=='trace':
            for row in log.events(): print(encode(row))
        else:
            s=log.view(a.revision)
            if not s['cfg']: p.error('no mandate at requested journal boundary')
            print(encode(dict(revision=s['rev'],as_of=s['tick'],result=compare(s))))
    finally: log.close()


if __name__=='__main__': main()
