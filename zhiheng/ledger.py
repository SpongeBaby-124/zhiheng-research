"""One mandate per SQLite file, one local owner. Batch append is the commit point."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from .contracts import encode

try:
    import fcntl
except ImportError:  # Windows 环境无 fcntl，回退到标准库 msvcrt 文件锁
    fcntl = None
    import msvcrt


def _acquire_file_lock(fh) -> None:
    """跨平台非阻塞排他文件锁。"""
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)


def _release_file_lock(fh) -> None:
    """释放跨平台文件锁。"""
    if fcntl is not None:
        fcntl.flock(fh, fcntl.LOCK_UN)
    else:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def _empty_state():
    return dict(rev=0, wake=0, tick=0, cfg={}, jobs={}, facts={}, plans=[],
                review_at=None, handled=0, account=None, world=None, memory=None)


def _apply_event(s, n, k, p):
    """把单条账本事件增量应用到状态视图 s 上。"""
    if k == 'OPEN':
        s['cfg'], s['tick'] = p['cfg'], p['tick']
    elif k == 'UNIVERSE':
        s['cfg']['universe'] = p['universe']
    elif k in ('CLOCK', 'IDLE_CLOCK'):
        s['tick'] = p['tick']
    elif k == 'FACT':
        s['facts'][p['id']] = p
    elif k == 'TICKET':
        s['jobs'][p['key']] = {**p, 'state': 'queued'}
    elif k == 'STATE':
        s['jobs'][p['key']]['state'] = p['state']
    elif k == 'PLAN':
        s['plans'].append(p)
    elif k == 'ACCOUNT':
        s['account'] = p
    elif k == 'WORLD':
        s['world'] = p
    elif k == 'MEMORY':
        s['memory'] = p
    elif k == 'ROUND':
        s['handled'] = n
        # 被拒决策（lenient DIAGNOSTIC）的 ROUND 只带 action/reason/rejected
        s['review_at'] = p['decision'].get('review_at')
    if k not in ('LATE', 'STALE', 'DIAGNOSTIC', 'ACCOUNT', 'WORLD', 'MEMORY'):
        s['rev'] = n
    if k in ('OPEN', 'CLOCK', 'FACT', 'UNIVERSE') or (k == 'STATE' and p['state'] in ('done', 'blocked', 'cancelled')):
        s['wake'] = n


def _clone_view(s):
    """返回隔离副本，避免调用方原地修改（如 engine.advance() 改写 tick）污染缓存。"""
    cfg = dict(s['cfg'])
    if 'universe' in cfg:
        cfg['universe'] = list(cfg['universe'])
    if 'sources' in cfg:
        cfg['sources'] = list(cfg['sources'])
    if 'skills' in cfg:
        cfg['skills'] = list(cfg['skills'])
    return dict(
        rev=s['rev'], wake=s['wake'], tick=s['tick'], cfg=cfg,
        jobs={k: dict(v) for k, v in s['jobs'].items()},
        facts=dict(s['facts']), plans=list(s['plans']),
        review_at=s['review_at'], handled=s['handled'],
        account=s['account'], world=s['world'], memory=s['memory'],
    )


class Ledger:
    def __init__(self, path=':memory:'):
        self.guard = None
        self._cache = None
        self._cache_seq = 0
        if str(path) != ':memory:':
            path = Path(path).resolve()
            self.guard = open(str(path) + '.owner', 'a+b')
            try:
                _acquire_file_lock(self.guard)
            except (BlockingIOError, OSError):
                self.guard.close()
                raise RuntimeError('mandate database already has a local writer') from None
        try:
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('CREATE TABLE IF NOT EXISTS log (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)')
        except BaseException:
            if self.guard:
                try:
                    _release_file_lock(self.guard)
                except OSError:
                    pass
                self.guard.close()
            raise

    def close(self):
        self.db.close()
        if self.guard:
            try:
                _release_file_lock(self.guard)
            except OSError:
                pass
            self.guard.close()

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            # 事务回滚后立即失效缓存，防止事务内读过缓存留下脏数据
            self._cache = None
            self._cache_seq = 0
            raise

    def add(self, kind, payload):
        self.db.execute('INSERT INTO log(kind,payload) VALUES(?,?)', (kind, encode(payload)))

    def events(self, until=None):
        return [{'seq': s, 'kind': k, 'data': json.loads(p)} for s, k, p in self.db.execute(
            'SELECT seq,kind,payload FROM log WHERE seq<=coalesce(?,seq) ORDER BY seq', (until,))]

    def view(self, until=None):
        if until is not None:
            s = _empty_state()
            for event in self.events(until):
                _apply_event(s, event['seq'], event['kind'], event['data'])
            return s
        # 增量缓存路径：仅拉取 seq > _cache_seq 的新增事件，把 O(n^2.2) 降为均摊 O(1)
        max_seq = self.db.execute('SELECT coalesce(max(seq), 0) FROM log').fetchone()[0]
        if self._cache is None or max_seq < self._cache_seq:
            self._cache = _empty_state()
            self._cache_seq = 0
        if max_seq > self._cache_seq:
            for seq, kind, payload in self.db.execute(
                'SELECT seq,kind,payload FROM log WHERE seq>? ORDER BY seq', (self._cache_seq,)
            ):
                _apply_event(self._cache, seq, kind, json.loads(payload))
                self._cache_seq = seq
        return _clone_view(self._cache)
