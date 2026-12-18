"""One mandate per SQLite file, one local owner. Batch append is the commit point."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import sqlite3
from .contracts import encode


class Ledger:
    def __init__(self, path=':memory:'):
        self.guard = None
        if str(path) != ':memory:':
            path = Path(path).resolve()
            self.guard = open(str(path) + '.owner', 'a+b')
            try:
                fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.guard.close()
                raise RuntimeError('mandate database already has a local writer') from None
        try:
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('CREATE TABLE IF NOT EXISTS log (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)')
        except BaseException:
            if self.guard: self.guard.close()
            raise

    def close(self):
        self.db.close()
        if self.guard: self.guard.close()

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def add(self, kind, payload):
        self.db.execute('INSERT INTO log(kind,payload) VALUES(?,?)', (kind, encode(payload)))

    def events(self, until=None):
        return [{'seq': s, 'kind': k, 'data': json.loads(p)} for s, k, p in self.db.execute(
            'SELECT seq,kind,payload FROM log WHERE seq<=coalesce(?,seq) ORDER BY seq', (until,))]

    def view(self, until=None):
        s = dict(rev=0, wake=0, tick=0, cfg={}, jobs={}, facts={}, plans=[], review_at=None, handled=0, account=None, world=None, memory=None)
        for event in self.events(until):
            k, p, n = event['kind'], event['data'], event['seq']
            if k == 'OPEN': s['cfg'], s['tick'] = p['cfg'], p['tick']
            elif k == 'UNIVERSE': s['cfg']['universe'] = p['universe']
            elif k in ('CLOCK','IDLE_CLOCK'): s['tick'] = p['tick']
            elif k == 'FACT': s['facts'][p['id']] = p
            elif k == 'TICKET': s['jobs'][p['key']] = {**p, 'state':'queued'}
            elif k == 'STATE': s['jobs'][p['key']]['state'] = p['state']
            elif k == 'PLAN': s['plans'].append(p)
            elif k == 'ACCOUNT': s['account'] = p
            elif k == 'WORLD': s['world'] = p
            elif k == 'MEMORY': s['memory'] = p
            elif k == 'ROUND':
                s['handled'] = n
                # 被拒决策（lenient DIAGNOSTIC）的 ROUND 只带 action/reason/rejected
                s['review_at'] = p['decision'].get('review_at')
            if k not in ('LATE', 'STALE', 'DIAGNOSTIC', 'ACCOUNT', 'WORLD', 'MEMORY'): s['rev'] = n
            if k in ('OPEN','CLOCK','FACT','UNIVERSE') or (k=='STATE' and p['state'] in ('done','blocked','cancelled')):
                s['wake'] = n
        return s
