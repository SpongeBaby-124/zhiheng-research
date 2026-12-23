"""楚门的股市：让引擎（含 AI planner）在截断的真实历史里自己跑，并对每次行为留全量日志。

每个交易日 d（收盘后，tick=(d+1)*24）：
  1. 先结算昨天挂的单（按 close[d] 成交；可设 fill_ratio 做部分成交）
  2. 生成 ACCOUNT 快照（现金/持仓/价格/权益/未成交订单/as_of）写进账本 → planner 能看到账户
  3. work 取数（SimMarket 只给 close<=d 的 K 线）→ ingest Fact
  4. engine.run() → planner 给出 Decision（AI 或规则）；publish 带 target 权重 + why_better + evidence + rejudge_if
  5. 程序按 target 与账户算 orders（broker.compute_orders）；每周（day%7==3）挂单，次日按 close 成交
  6. 记录全部日志：账本事件、每日权益、成交回执、planner 决策

日志目录：runs/truman_<时间戳>/（ledger.jsonl / daily.jsonl / fills.jsonl / decisions.jsonl / summary.json）
"""
from __future__ import annotations

import asyncio
import json
import math
import statistics as st
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import os
from pathlib import Path
import tempfile

from .context import live_facts
from .contracts import Fact
from .interventions import apply_price_paths, synthetic_news, anonymize, make_fake_coins
from .engine import ResearchEngine
from .ledger import Ledger
from .runner import build_fact, _live_id

QUANT = Decimal('0.00000001')
DAY_MS = 86_400_000
FEE = 0.001
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get('CHUMEN_DATA', str(ROOT.parent / 'data')))


class SimMarket:
    def __init__(self, closes, raw_dir):
        self.closes = closes
        self.raw_dir = Path(raw_dir)
        self.now_ms = None

    def window_return(self, symbol, *, interval='1d', window=7, now_ms=None):
        now = int(now_ms if now_ms is not None else self.now_ms)
        d = now // DAY_MS - 1
        c = self.closes.get(symbol)
        if not c or any((d - i) not in c for i in range(window + 1)):
            raise RuntimeError(f'{symbol}: no data at day {d}')
        rows = []
        for i in range(window + 1):
            day = d - window + i
            close = c[day]
            rows.append([day * DAY_MS, close, close, close, close, '0', (day + 1) * DAY_MS - 1])
        body = json.dumps(rows, separators=(',', ':'), sort_keys=True)
        meta = dict(symbol=symbol, interval=interval, window=window, end_time=(d + 1) * DAY_MS - 1,
                    request_url=f'sim://{symbol}', fetched_at_ms=now)
        rel = f'klines/{symbol}-1d-{(d + 1) * DAY_MS - 1}.json'
        target = self.raw_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            # 先写同目录临时文件再原子替换，避免并行进程读到被截断的半截文件
            tmp = target.with_name(f'{target.name}.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(dict(meta=meta, sha256=sha256(body.encode()).hexdigest(),
                                           response=rows), ensure_ascii=False, sort_keys=True),
                           encoding='utf-8')
            os.replace(tmp, target)
        first, last = Decimal(rows[0][4]), Decimal(rows[-1][4])
        return dict(symbol=symbol, interval=interval, window=window, end_time=meta['end_time'],
                    window_start_ms=rows[0][0], window_end_ms=rows[-1][6],
                    available_ms=rows[-1][6] + 1, first_close=str(first), last_close=str(last),
                    value=(last / first - 1).quantize(QUANT), raw_ref=rel, request_url=meta['request_url'])


def load_closes(universe):
    out = {}
    for sym in universe:
        rows = json.loads((DATA_DIR / 'eval' / f'klines-{sym}.json').read_text(encoding='utf-8'))['rows']
        out[sym] = {int(r[0]) // DAY_MS: r[4] for r in rows}
    return out


def _universe_at(closes, day):
    return [s for s in closes if day in closes[s] and (day - 7) in closes[s]]


def build_world(closes, universe, scenario=None, *, seed=42):
    """按 scenario 篡改楚门的股市：改价格路径 / 造新闻 / 匿名化币名。返回 (world, meta)。"""
    from .worlddata import WorldData
    scenario = scenario or {}
    d = WorldData.load(universe)
    news, reddit = list(d['news_rows']), list(d['reddit_rows'])
    log = apply_price_paths(closes, scenario.get('price_paths'))
    fake_q = {}
    if scenario.get('fake_coins'):
        last_day = max(max(c) for c in closes.values())
        added, fake_q, flog = make_fake_coins(scenario['fake_coins'], closes, last_day, seed=seed)
        closes.update(added); log = log + flog
        universe = sorted(set(universe) | set(added))
    if scenario.get('synthetic_news'):
        syn = synthetic_news(log, seed=seed)
        news = news + syn
        log = [dict(x, synthetic_news=len(syn)) for x in log]
    from .worlddata import _qvols
    qvol = _qvols(universe)
    qvol.update(fake_q)
    mapping = None
    if scenario.get('alias'):
        closes, news, reddit, universe, mapping = anonymize(closes, news, universe, reddit)
        # qvol 的 key 是真实币名，必须跟着 alias 重映射，否则 qv24_musd 全部生成不出来
        qvol = {mapping.get(k, k): v for k, v in qvol.items()}
    # 匿名化后 BTC 的代号随映射变化；同时告诉 WorldData 已匿名，禁止向 AI 暴露能反推真币的基准
    w = WorldData(closes, universe, news_rows=news, reddit_rows=reddit,
                  macro=d['macro'], chain=d['chain'], fng=d['fng'], qvol=qvol,
                  aliased=bool(mapping), btc_symbol=((mapping or {}).get('BTCUSDT') or 'BTCUSDT'))
    return w, dict(price_paths=log, alias=mapping, synthetic_news=bool(scenario.get('synthetic_news'))), closes, universe


async def run_world(closes, start_day, days, scenario=None, *, budget=400_000, planner=None, world=None,
                    timeout=30, verbose=False, init_cash=1000.0, log_dir=None, fill_ratio=1.0, worker=None):
    """逐日模拟入口。原始行情留痕目录按运行隔离：有 log_dir 用其下 sim_raw，否则用临时目录并在结束时清理。"""
    tmp = None
    if log_dir:
        raw_dir = Path(log_dir) / 'sim_raw'
    else:
        tmp = tempfile.TemporaryDirectory(prefix='zhiheng_sim_raw_')
        raw_dir = Path(tmp.name)
    try:
        return await _run_world_impl(closes, start_day, days, scenario, budget=budget, planner=planner, world=world,
                                     timeout=timeout, verbose=verbose, init_cash=init_cash, log_dir=log_dir,
                                     fill_ratio=fill_ratio, worker=worker, raw_dir=raw_dir)
    finally:
        if tmp is not None:
            tmp.cleanup()


async def _run_world_impl(closes, start_day, days, scenario=None, *, budget=400_000, planner=None, world=None,
                          timeout=30, verbose=False, init_cash=1000.0, log_dir=None, fill_ratio=1.0, worker=None,
                          raw_dir=None):
    closes = {s: dict(d) for s, d in closes.items()}
    if scenario and scenario.get('shock'):
        for sym, rules in scenario['shock'].items():
            for day_s, mult in rules.items():
                day = int(day_s)
                for d in list(closes[sym]):
                    if d >= day:
                        closes[sym][d] = str(float(closes[sym][d]) * float(mult))
    events = (scenario or {}).get('events') or []

    market = SimMarket(closes, raw_dir)
    log = Ledger()
    if planner is None:
        raise ValueError('run_world 需要显式传入 planner（AI）；规则 planner 不用于实验')
    base_readers = {'market': None, 'coverage': None}
    if worker is not None:
        base_readers['disclosure'] = None   # 进 cfg['skills']，planner 才能开工单
    engine = ResearchEngine(log, planner, base_readers,
                            slots=3, timeout=timeout, context_bytes=budget, lenient=True)
    universe = _universe_at(closes, start_day)
    metric = 'ret7d_closed'
    cfg = dict(universe=universe, metric=metric, sources=['sim-market', 'world'], window_days=7, interval='1d')
    engine.open(universe=universe, metric=metric, sources=['sim-market', 'world'], tick=start_day * 24)
    engine.advance(start_day * 24)

    async def market_reader(ticket, report):
        obs = market.window_return(ticket['subject'], interval='1d', window=7, now_ms=market.now_ms)
        f = build_fact(obs, cfg, _live_id(log, obs['symbol'], metric))
        # 同 id（metric:sym:date）的事实当天宿主已经注入过；重复派 market/coverage 工单不再重报，
        # 否则 engine.ingest 会因同 id 值相等也判 evidence ID collision 把工单打成 blocked。
        if log.view()['facts'].get(f.id) is not None:
            return
        report(f)

    def _date_of(dd):
        return datetime.fromtimestamp(dd * 86400, timezone.utc).strftime('%Y-%m-%d')

    async def disclosure_reader(ticket, report):
        # 通用 worker：自带只读数据工具（按需取数）；所有工具只能看当前 sim 时点及之前的数据（无未来函数）
        import functools, time as _time
        s = log.view()
        tick = s['tick']
        today = tick // 24 - 1
        mem = s.get('memory') or {}
        trace, started = [], _time.time()
        # 先在事件循环线程里把可用事实快照出来：worker 的同步工具会被 pydantic-ai 丢到线程池跑，
        # 不能在那里碰 sqlite 连接（Ledger）。快照不含未来（available > tick 已过滤）。
        # 排除已被更正（replaces）覆盖的旧事实，避免 worker 引用已作废的数据
        _all_ev = [ev['data'] for ev in log.events()
                   if ev['kind'] == 'FACT' and ev['data'].get('available', 0) <= tick]
        _replaced = {f.get('replaces') for f in _all_ev if f.get('replaces')}
        facts_snap = [f for f in _all_ev if f['id'] not in _replaced]
        # 当前仍有效（未过期、未被覆盖）的事实：行情/宏观类查询只能用这批
        live_snap = list(live_facts(s).values())

        def _all_facts():
            return facts_snap

        def _live_facts():
            return live_snap

        def get_universe() -> str:
            """列出当前可研究的标的代码（匿名后的 symbol 列表）。无参数。"""
            return json.dumps(sorted(universe), ensure_ascii=False)

        def get_account() -> str:
            """当前账户：日期、权益、现金比例(%)、持仓权重(按市值)、历史峰值、当前回撤(%)。无参数。"""
            return json.dumps({k: mem.get(k) for k in ('date', 'equity', 'cash_pct', 'positions',
                                                       'peak_equity', 'drawdown_pct')}, ensure_ascii=False)

        def get_history(days: int = 30) -> str:
            """近 days 天账户每日摘要（day/date/equity/cash_pct/n_pos）、最近 8 次决策（target/why_better/reason）和最近 12 笔成交。days 取 1-60。"""
            days = max(1, min(int(days), 60))
            return json.dumps(dict(history=(mem.get('history') or [])[-days:],
                                   decisions_recent=mem.get('decisions_recent'),
                                   fills_recent=mem.get('fills_recent')), ensure_ascii=False)

        def get_market(symbol: str, lookback_days: int = 30) -> str:
            """查某 symbol 截至今日的日线行情：近 lookback_days 根收盘价（1-120）、1/7/30日涨跌幅(%)、30日年化波动(%)、30日最大回撤(%)、24h成交额 qv24_musd 及 fact id。"""
            c = closes.get(symbol)
            if not c:
                return json.dumps(dict(error=f'unknown symbol {symbol}', universe=sorted(universe)), ensure_ascii=False)
            n = max(2, min(int(lookback_days), 120))
            ks = sorted(k for k in c if k <= today)[-n:]
            if len(ks) < 2:
                return json.dumps(dict(error='no data at this date'), ensure_ascii=False)
            px = [float(c[k]) for k in ks]

            def chg(m):
                return round((px[-1] / px[-1 - m] - 1) * 100, 2) if len(px) > m else None

            rets = [px[i] / px[i - 1] - 1 for i in range(1, len(px))]
            vol = round(st.pstdev(rets) * math.sqrt(365) * 100, 1) if len(rets) > 2 else None
            peak, mdd = px[0], 0.0
            for x in px:
                peak = max(peak, x)
                mdd = min(mdd, x / peak - 1)
            qv = qv_id = None
            for f in _live_facts():
                if f.get('metric') == 'qv24_musd' and f.get('subject') == symbol:
                    qv, qv_id = f.get('value'), f.get('id')
            return json.dumps(dict(symbol=symbol, as_of=_date_of(today), lookback_days=len(ks),
                                   closes=[[_date_of(k), px[i]] for i, k in enumerate(ks)],
                                   ret_1d_pct=chg(1), ret_7d_pct=chg(7), ret_30d_pct=chg(30),
                                   vol_30d_ann_pct=vol, max_dd_pct=round(mdd * 100, 2),
                                   qv24_musd=qv, qv24_fact_id=qv_id), ensure_ascii=False)

        def search_news(query: str = '', subject: str = '', days: int = 7, limit: int = 20) -> str:
            """搜索新闻/帖子原文（含已归档的旧闻，按当时可见时点）：query 关键词(可空)、subject 限定标的代码(可空=全部)、days 回溯天数(1-60)、limit 条数(1-40)。返回 fact id、date、subject、metric、title、link。"""
            dnum, lim = max(1, min(int(days), 60)), max(1, min(int(limit), 40))
            cutoff = tick - dnum * 24
            q = (query or '').strip().lower()
            rows = []
            for f in _all_facts():
                if f.get('metric') not in ('news', 'macro_news', 'reddit'):
                    continue
                if f['available'] < cutoff:
                    continue
                if subject and f.get('subject') != subject:
                    continue
                text = (f.get('value') or '')
                if q and q not in text.lower() and q not in (f.get('subject') or '').lower():
                    continue
                rows.append(f)
            rows.sort(key=lambda f: (-f['available'], f['id']))
            out = [dict(id=f['id'], date=_date_of(f['available'] // 24 - 1), subject=f.get('subject'),
                        metric=f.get('metric'), title=(f.get('value') or '')[:400], link=f.get('ref'))
                   for f in rows[:lim]]
            return json.dumps(dict(n_matched=len(rows), returned=len(out), items=out), ensure_ascii=False)

        def get_macro() -> str:
            """最新宏观快照：近 7 天最新的 fng / tvl_busd / stablecoin_busd / macro_* 事实（含 fact id 与值），以及最近 10 条宏观新闻标题。无参数。"""
            cut = tick - 7 * 24
            latest, mnews = {}, []
            for f in _live_facts():
                m = f.get('metric') or ''
                if f['available'] < cut:
                    continue
                if m == 'macro_news':
                    mnews.append(f)
                elif m in ('fng', 'tvl_busd', 'stablecoin_busd') or 'macro' in m:
                    if m not in latest or f['available'] > latest[m]['available']:
                        latest[m] = f
            mnews.sort(key=lambda f: (-f['available'], f['id']))
            return json.dumps(dict(latest=[dict(id=f['id'], date=_date_of(f['available'] // 24 - 1),
                                                metric=f.get('metric'), subject=f.get('subject'),
                                                value=f.get('value'), link=f.get('ref')) for f in latest.values()],
                                   macro_news=[dict(id=f['id'], date=_date_of(f['available'] // 24 - 1),
                                                    title=(f.get('value') or '')[:300], link=f.get('ref'))
                                               for f in mnews[:10]]), ensure_ascii=False)

        def get_fact(fact_id: str) -> str:
            """按 fact id 读取一条事实全文（只能读当前时点及之前可见的事实）。"""
            for f in _all_facts():
                if f.get('id') == fact_id:
                    return json.dumps(f, ensure_ascii=False)[:3000]
            return json.dumps(dict(error=f'fact {fact_id} not found (id 写错或该时点尚不可见)'), ensure_ascii=False)

        raw = [get_universe, get_account, get_history, get_market, search_news, get_macro, get_fact]
        wrapped = []
        for fn in raw:
            @functools.wraps(fn)
            def w(*a, _fn=fn, **k):
                out = _fn(*a, **k)
                trace.append(dict(tool=_fn.__name__,
                                  args={**{str(i): str(x)[:100] for i, x in enumerate(a)},
                                        **{kk: str(vv)[:100] for kk, vv in k.items()}},
                                  chars=len(out)))
                return out
            wrapped.append(w)

        agent = worker(wrapped) if callable(worker) else worker
        msg = json.dumps(dict(ticket={k: ticket.get(k) for k in ('key', 'skill', 'subject', 'question', 'acceptance', 'requires')},
                              today=mem.get('date')), ensure_ascii=False, sort_keys=True)
        res = await agent.run(msg)
        out = res.output
        d = out.model_dump() if hasattr(out, 'model_dump') else dict(out)
        d = dict(answer=str(d.get('answer') or ''), confidence=str(d.get('confidence') or ''),
                 findings=[str(x) for x in (d.get('findings') or [])][:4],
                 evidence=[str(x) for x in (d.get('evidence') or [])][:10], caveats=str(d.get('caveats') or ''))
        val = json.dumps(d, ensure_ascii=False)
        if len(val) > 1000:   # Fact.value 上限 1024 字符：逐字段收缩而不是硬切 JSON
            d = dict(answer=d['answer'][:300], confidence=d['confidence'][:10],
                     findings=[x[:100] for x in d['findings'][:3]], evidence=d['evidence'][:8],
                     caveats=d['caveats'][:100])
            val = json.dumps(d, ensure_ascii=False)
            if len(val) > 1000:
                val = val[:1000]
        report(Fact(id=f"worker:{ticket['key']}:{ticket['subject']}:{tick}", subject=ticket['subject'],
                    metric='worker_report', value=val, source='world', ref=f"worker://{ticket['key']}",
                    available=tick, expires=tick + 48))
        if log_dir:
            Path(log_dir).mkdir(parents=True, exist_ok=True)
            with open(Path(log_dir) / 'worker_calls.jsonl', 'a', encoding='utf-8') as fh:
                fh.write(json.dumps(dict(today=mem.get('date'), tick=tick,
                                         ticket={k: ticket.get(k) for k in ('key', 'subject', 'question', 'acceptance')},
                                         tools=trace, answer=d, ms=round((_time.time() - started) * 1000)),
                                    ensure_ascii=False) + '\n')

    readers = {'market': market_reader, 'coverage': market_reader}
    if worker is not None:
        readers['disclosure'] = disclosure_reader
    engine.readers = readers

    acct = dict(cash=float(init_cash), positions={}, prices={}, equity=float(init_cash),
                open_orders=[], as_of=start_day * 24)
    pending, fills_log, daily_log, decisions_log = [], [], [], []

    for i in range(days):
        d = start_day + i
        tick = (d + 1) * 24
        day_str = datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')

        # 1) 结算今天到期的单（按 close[d] 成交）
        for ob in [x for x in pending if x['due_day'] == d]:
            carry = []
            for o in ob['orders']:
                sym = o['symbol']
                if d not in closes.get(sym, {}):
                    continue
                px = float(closes[sym][d])
                qty = round(o['qty'] * fill_ratio, 8)
                if fill_ratio < 1.0:
                    # 部分成交：未成交的余量顺延到下一交易日，而不是直接丢弃
                    rem = round(o['qty'] - qty, 8)
                    if rem > 0:
                        carry.append(dict(o, qty=rem))
                if qty <= 0:
                    continue
                if o['side'] == 'sell':
                    qty = min(qty, acct['positions'].get(sym, 0.0))
                    if qty <= 0:
                        continue
                    acct['cash'] += qty * px - qty * px * FEE
                    acct['positions'][sym] = round(acct['positions'].get(sym, 0.0) - qty, 8)
                    if acct['positions'][sym] <= 1e-9:
                        acct['positions'].pop(sym, None)
                else:
                    if qty * px * (1 + FEE) > acct['cash']:
                        qty = math.floor(acct['cash'] / (px * (1 + FEE)) * 1e6) / 1e6
                    if qty <= 0:
                        continue
                    acct['cash'] -= qty * px * (1 + FEE)
                    acct['positions'][sym] = round(acct['positions'].get(sym, 0.0) + qty, 8)
                fills_log.append(dict(day=d, date=day_str, plan_day=ob['plan_day'], symbol=sym,
                                      side=o['side'], qty=qty, price=px, fee=round(qty * px * FEE, 4),
                                      partial=fill_ratio < 1.0))
            pending.remove(ob)
            if carry:
                pending.append(dict(due_day=d + 1, plan_day=ob['plan_day'], orders=carry))

        # 2) 收盘盯市 + ACCOUNT 快照（planner 能看到）
        acct['prices'] = {s: float(closes[s][d]) for s in universe if d in closes[s]}
        acct['equity'] = round(acct['cash'] + sum(q * acct['prices'].get(s, 0.0)
                                                  for s, q in acct['positions'].items()), 6)
        acct['as_of'] = tick
        acct['open_orders'] = [dict(symbol=o['symbol'], side=o['side'], qty=o['qty'], due_day=x['due_day'])
                               for x in pending for o in x['orders']]
        log.add('ACCOUNT', dict(acct))
        if verbose:
            print(f'{day_str} equity={acct["equity"]:.2f} cash={acct["cash"]:.2f} pos={acct["positions"]}')

        # 3) 时钟 + 当日取数
        market.now_ms = (d + 1) * DAY_MS
        engine.advance(tick)
        for s in universe:
            try:
                obs = market.window_return(s, interval='1d', window=7, now_ms=market.now_ms)
            except Exception:
                continue
            engine.ingest(build_fact(obs, cfg, _live_id(log, s, metric)))

        # 3b) 世界数据层（市场派生、新闻、资金费率、恐慌贪婪）
        if world is not None:
            wf = world.facts(d, tick)
            for f in wf:
                try:
                    engine.ingest(Fact(**f))
                except Exception as e:
                    if verbose:
                        print('skip fact', f.get('id'), e)
            log.add('WORLD', dict(day=d, date=day_str, facts=len(wf),
                                  fng=world.fng.get(d), news_today=len(world.news.get(day_str, []))))

        # 3c) 记忆：当前持仓权重 / 权益峰值与回撤 / 历史摘要 / 最近决策与成交 / 旧新闻归档
        #     让 planner 能回溯过去（旧 fact 已过期不在 evidence 里，只能看这里）
        peak = max([init_cash] + [x['equity'] for x in daily_log] + [acct['equity']])
        pweights = {s: round(float(q) * acct['prices'].get(s, 0.0) / acct['equity'], 4)
                    for s, q in acct['positions'].items()
                    if float(q) > 0 and acct['prices'].get(s, 0.0) > 0}
        hist = []
        for x in daily_log[-30:]:
            hist.append(dict(day=x['day'], date=x['date'], equity=round(x['equity'], 2),
                             cash_pct=round(100.0 * x['cash'] / x['equity'], 1) if x['equity'] else None,
                             n_pos=len(x['positions'])))
        recent_dec = [dict(day=x['day'], action=x.get('action'),
                           target=x.get('target'),
                           why_better=(x.get('why_better') or '')[:300],
                           reason=(x.get('reason') or '')[:200])
                      for x in decisions_log[-8:]]
        recent_fills = [dict(day=x['day'], symbol=x['symbol'], side=x['side'],
                             qty=x['qty'], price=x['price']) for x in fills_log[-12:]]
        archive = []
        for back in range(1, 15):
            dd = d - back
            key = datetime.fromtimestamp(dd * 86400, timezone.utc).strftime('%Y-%m-%d')
            rows = world.news.get(key, []) if world is not None else []
            if rows:
                archive.append(dict(day=key, n=len(rows),
                                    titles=[(r.get('title') or '')[:140] for r in rows[:25]]))
        bench = {}
        try:
            per = {}
            for sym in universe:
                cs = closes.get(sym) or {}
                if start_day in cs and d in cs and float(cs[start_day]) > 0:
                    per[sym] = float(cs[d]) / float(cs[start_day]) - 1
            if per:
                ew = sum(per.values()) / len(per)
                mine = acct['equity'] / init_cash - 1
                bench = dict(ew_pct=round(ew * 100, 2), your_pct=round(mine * 100, 2),
                             excess_vs_ew_pct=round((mine - ew) * 100, 2))
                # 匿名化时绝不能写 btc_pct：AI 对比收益就能反推出哪个代号是 BTC
                aliased = bool(getattr(world, 'aliased', False)) or bool((scenario or {}).get('alias'))
                if not aliased:
                    b = closes.get(getattr(world, 'btc_symbol', None) or 'BTCUSDT')
                    if b and start_day in b and d in b and float(b[start_day]) > 0:
                        bench['btc_pct'] = round((float(b[d]) / float(b[start_day]) - 1) * 100, 2)
        except Exception:
            pass
        log.add('MEMORY', dict(
            day=d, date=day_str, equity=round(acct['equity'], 2), bench=bench,
            positions=pweights, cash_pct=round(100.0 * acct['cash'] / acct['equity'], 1) if acct['equity'] else None,
            peak_equity=round(peak, 2),
            drawdown_pct=round(100.0 * (acct['equity'] / peak - 1), 2) if peak else None,
            history=hist, decisions_recent=recent_dec, fills_recent=recent_fills,
            news_archive=archive,
            note='历史摘要与旧新闻仅供回溯；evidence 引用只能填本轮 evidence 里的 id（旧 id 已过期会被拒）。'))

        # 4) engine.run() -> planner 决策
        before_rev = log.view()['rev']
        state = await engine.run(rounds=16)
        plan = state['plans'][-1] if state['plans'] else None
        for ev in log.events():
            if ev['seq'] > before_rev and ev['kind'] == 'ROUND':
                dec = ev['data']['decision']
                decisions_log.append(dict(day=d, date=day_str, seq=ev['seq'],
                                          action=dec.get('action'), reason=dec.get('reason'),
                                          target=dec.get('target'), why_better=dec.get('why_better'),
                                          evidence=dec.get('evidence'), rejudge_if=dec.get('rejudge_if'),
                                          add=dec.get('add'), cancel=dec.get('cancel'),
                                          review_at=dec.get('review_at'), equity=acct['equity'],
                                          rejected=dec.get('rejected')))

        # 5) 只要当天有新 PLAN 挂单就次日 close 成交（不再每周一次；是否调仓由 AI 每次决策决定）
        today_plan = None
        for ev in log.events():
            if ev['seq'] > before_rev and ev['kind'] == 'PLAN':
                today_plan = ev['data']
        if today_plan and today_plan.get('orders') is not None:
            # 新的完整目标权重取代旧的顺延挂单，避免两批订单叠加下单
            pending.clear()
            new_orders = today_plan['orders'].get('orders') or []
            if new_orders:
                pending.append(dict(due_day=d + 1, plan_day=d, orders=new_orders))

        daily_log.append(dict(day=d, date=day_str, equity=acct['equity'], cash=round(acct['cash'], 4),
                              positions=dict(acct['positions']),
                              sel=(plan or {}).get('selected'), status=(plan or {}).get('status'),
                              target=(plan or {}).get('target'), orders=(plan or {}).get('orders'),
                              events=[e for e in events if e.get('day') == d]))
        if log_dir:
            ld = Path(log_dir); ld.mkdir(parents=True, exist_ok=True)
            (ld / 'daily.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in daily_log), encoding='utf-8')
            (ld / 'decisions.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in decisions_log), encoding='utf-8')
            (ld / 'fills.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in fills_log), encoding='utf-8')
            (ld / 'progress.json').write_text(json.dumps(dict(day=d, date=day_str, equity=acct['equity'])), encoding='utf-8')

    events_all = log.events()
    log.close()
    nums = [x['equity'] for x in daily_log] or [float(init_cash)]
    rets = [nums[i + 1] / nums[i] - 1 for i in range(len(nums) - 1)]
    # 有效决策数剔除被引擎拒收的无效轮次，同时保留 rejected_decisions 便于排查
    summary = dict(start_day=start_day, days=days, init_cash=init_cash, final_equity=round(nums[-1], 2),
                   total_pct=round((nums[-1] / init_cash - 1) * 100, 2),
                   sharpe=(round(st.mean(rets) / sd * math.sqrt(365), 2) if (len(rets) > 2 and (sd := st.stdev(rets)) > 0) else None),
                   fills=len(fills_log),
                   decisions=sum(1 for x in decisions_log if not x.get('rejected')),
                   rejected_decisions=sum(1 for x in decisions_log if x.get('rejected')),
                   log_dir=str(log_dir) if log_dir else None)

    if log_dir:
        ld = Path(log_dir)
        ld.mkdir(parents=True, exist_ok=True)
        (ld / 'ledger.jsonl').write_text(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events_all), encoding='utf-8')
        (ld / 'daily.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in daily_log), encoding='utf-8')
        (ld / 'fills.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in fills_log), encoding='utf-8')
        (ld / 'decisions.jsonl').write_text(''.join(json.dumps(x, ensure_ascii=False) + '\n' for x in decisions_log), encoding='utf-8')
        (ld / 'summary.json').write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding='utf-8')
    return dict(daily=daily_log, fills=fills_log, decisions=decisions_log, summary=summary)


if __name__ == '__main__':
    import sys
    from .llm import make_agent
    from .worlddata import WorldData
    uni = list(json.loads((ROOT / 'configs/binance-spot-7d.json').read_text(encoding='utf-8'))['universe'])
    closes0 = load_closes(uni)
    scen = {}
    if len(sys.argv) > 2:
        scen = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))
    world0, meta, closes0, uni = build_world(closes0, uni, scen)
    agent = make_agent('deepseek-v4.1-flash')
    async def planner(ctx):
        return (await agent.run(json.dumps(ctx, ensure_ascii=False, sort_keys=True))).output
    start = int(datetime(2025, 6, 4, tzinfo=timezone.utc).timestamp()) // 86400
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 60
    ld = ROOT / 'runs' / ('truman_' + datetime.now().strftime('%Y%m%d_%H%M%S'))
    out = asyncio.run(run_world(closes0, start, days, scenario=scen, world=world0, planner=planner, log_dir=ld))
    (ld / 'interventions.json').write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding='utf-8')
    print(json.dumps(out['summary'], ensure_ascii=False))
