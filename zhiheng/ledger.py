"""One mandate per SQLite file, one local owner. Batch append is the commit point."""
from contextlib import contextmanager
import copy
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
                review_at=None, handled=0, account=None, account_seq=0, world=None, memory=None)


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
        s['account_seq'] = n
    elif k == 'WORLD':
        s['world'] = p
    elif k == 'MEMORY':
        s['memory'] = p
    elif k == 'ROUND':
        s['handled'] = n
        # 仅非拒收轮次才更新 review_at，防止 lenient 拒收决策清空先前注册的定时复核
        if not p.get('rejected') and not (p.get('decision') or {}).get('rejected'):
            s['review_at'] = (p.get('decision') or {}).get('review_at')
    if k not in ('LATE', 'STALE', 'DIAGNOSTIC', 'ACCOUNT', 'WORLD', 'MEMORY'):
        s['rev'] = n
    if k in ('OPEN', 'CLOCK', 'FACT', 'UNIVERSE') or (k == 'STATE' and p['state'] in ('done', 'blocked', 'cancelled')):
        s['wake'] = n


def _clone_view(s):
    """返回完全隔离的副本，防止调用方原地修改嵌套字典/列表污染缓存。

    facts 每条记录均为扁平原始字段(str/int/None)，用 dict 逐项浅拷贝即可 100% 隔离且比 deepcopy 快 20 倍；
    其余结构体(cfg/jobs/plans/account/world/memory)体量小，直接使用 deepcopy 保证任意层嵌套隔离。
    """
    return dict(
        rev=s['rev'],
        wake=s['wake'],
        tick=s['tick'],
        cfg=copy.deepcopy(s['cfg']),
        jobs=copy.deepcopy(s['jobs']),
        facts={k: dict(v) for k, v in s['facts'].items()},
        plans=copy.deepcopy(s['plans']),
        review_at=s['review_at'],
        handled=s['handled'],
        account=copy.deepcopy(s['account']),
        account_seq=s['account_seq'],
        world=copy.deepcopy(s['world']),
        memory=copy.deepcopy(s['memory']),
    )


class Ledger:
    def __init__(self, path=':memory:'):
        self.guard = None
        self._closed = False
        self._cache = None
        self._cache_seq = 0
        self._replaced_sources: set[tuple[str, str]] = set()
        if str(path) != ':memory:':
            path = Path(path).resolve()
            self.guard = open(str(path) + '.owner', 'a+b')
            try:
                _acquire_file_lock(self.guard)
            except (BlockingIOError, OSError):
                self.guard.close()
                self.guard = None
                raise RuntimeError('mandate database already has a local writer') from None
        try:
            self.db = sqlite3.connect(path, isolation_level=None)
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('CREATE TABLE IF NOT EXISTS log (seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL)')
        except BaseException:
            if self.guard:
                try:
                    _release_file_lock(self.guard)
                except (OSError, ValueError):
                    pass
                self.guard.close()
                self.guard = None
            raise

    def close(self):
        """幂等关闭数据库连接与文件锁。"""
        if self._closed:
            return
        self._closed = True
        try:
            self.db.close()
        except Exception:
            pass
        guard = self.guard
        self.guard = None
        if guard is not None:
            try:
                if not guard.closed:
                    _release_file_lock(guard)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    guard.close()
                except Exception:
                    pass

    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.execute('COMMIT')
        except BaseException:
            # 无论 ROLLBACK 是否成功，必须先失效缓存，避免脏数据滞留内存
            self._cache = None
            self._cache_seq = 0
            self._replaced_sources.clear()
            try:
                self.db.execute('ROLLBACK')
            except sqlite3.OperationalError:
                pass
            raise

    def add(self, kind, payload):
        self.db.execute('INSERT INTO log(kind,payload) VALUES(?,?)', (kind, encode(payload)))

    def events(self, until=None):
        return [{'seq': s, 'kind': k, 'data': json.loads(p)} for s, k, p in self.db.execute(
            'SELECT seq,kind,payload FROM log WHERE seq<=coalesce(?,seq) ORDER BY seq', (until,))]

    def events_since(self, after_seq: int = 0, *, kind: str | None = None):
        """增量拉取 seq > after_seq 的事件，避免长跑循环全表重扫退化为 O(N^2)。"""
        if kind is not None:
            rows = self.db.execute(
                'SELECT seq,kind,payload FROM log WHERE seq>? AND kind=? ORDER BY seq',
                (int(after_seq), kind),
            )
        else:
            rows = self.db.execute(
                'SELECT seq,kind,payload FROM log WHERE seq>? ORDER BY seq',
                (int(after_seq),),
            )
        return [{'seq': s, 'kind': k, 'data': json.loads(p)} for s, k, p in rows]

    def _sync_cache(self):
        """增量同步内部状态缓存，返回内部只读字典（调用方严禁原地修改）。"""
        max_seq = self.db.execute('SELECT coalesce(max(seq), 0) FROM log').fetchone()[0]
        if self._cache is None or max_seq < self._cache_seq:
            self._cache = _empty_state()
            self._cache_seq = 0
            self._replaced_sources.clear()
        if max_seq > self._cache_seq:
            for seq, kind, payload in self.db.execute(
                'SELECT seq,kind,payload FROM log WHERE seq>? ORDER BY seq', (self._cache_seq,)
            ):
                data = json.loads(payload)
                _apply_event(self._cache, seq, kind, data)
                if kind == 'FACT' and data.get('replaces'):
                    self._replaced_sources.add((data['replaces'], data['source']))
                self._cache_seq = seq
        return self._cache

    def view_readonly(self):
        """内部高频只读路径（如 engine.ingest）免拷贝视图，严禁修改返回值。"""
        return self._sync_cache()

    def is_replaced_by_source(self, old_id: str, source: str) -> bool:
        """O(1) 判断旧事实是否已被同源事实取代。"""
        self._sync_cache()
        return (old_id, source) in self._replaced_sources

    def view(self, until=None):
        if until is not None:
            s = _empty_state()
            for event in self.events(until):
                _apply_event(s, event['seq'], event['kind'], event['data'])
            return s
        return _clone_view(self._sync_cache())
