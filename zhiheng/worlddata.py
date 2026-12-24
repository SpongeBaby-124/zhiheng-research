"""楚门的股市的输入层：市场派生指标 + 新闻标题 + 资金费率 + 恐慌贪婪 + 宏观。

全部产出为 Fact 行（dict），subject 必须在 mandate.universe 内（全市场事实挂 'MARKET'）：
  market:  ret1d_pct / ret30d_pct / vol30_pct / dd30_pct / qv24_musd / ram7 / ram30 / eff14 / dd30_z / qv_ratio / cs_rank_ram7
  breadth: breadth_7d_pct / breadth_30d_pct / mkt_median_ret7d_pct / mkt_dispersion_7d_pct（subject='MARKET'）
  funding: funding_3d（非匿名模式且存在 funding.json 时产出，匿名模式下禁止按 BTC/ETH 暴露单币指纹）
  fng:     fng（subject='MARKET'，全市场情绪；宏观/TVL/稳定币/macro_news 同样挂 MARKET）
  news:    news（标题，每条挂在标题提到的币上；未命中成分币的宏观新闻挂 MARKET 用 macro_news）
"""
import json
import os
from pathlib import Path
import re
import statistics as st
import sys
from datetime import datetime, timezone
from hashlib import sha1

from .interventions import AMBIGUOUS_TICKERS

DAY_MS = 86_400_000
ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DATA_DIR = ROOT.parent / 'data'
_INIT_DATA_DIR = Path(os.environ.get('CHUMEN_DATA', str(_DEFAULT_DATA_DIR)))
DATA_DIR = _INIT_DATA_DIR


def get_data_dir() -> Path:
    """动态解析数据目录：若测试显式改写了模块级 DATA_DIR 则尊重之，否则实时读取 CHUMEN_DATA。"""
    if DATA_DIR != _INIT_DATA_DIR:
        return Path(DATA_DIR)
    env_dir = os.environ.get('CHUMEN_DATA')
    return Path(env_dir) if env_dir else _DEFAULT_DATA_DIR


SYM_NAMES = {
    'BTCUSDT': [r'bitcoin', r'\bBTC\b'], 'ETHUSDT': [r'ethereum', r'\bETH\b'],
    'SOLUSDT': [r'solana'], 'XRPUSDT': [r'\bXRP\b', r'ripple'],
    'BNBUSDT': [r'\bBNB\b'], 'DOGEUSDT': [r'dogecoin', r'\bDOGE\b'],
    'ADAUSDT': [r'cardano'], 'LINKUSDT': [r'chainlink'],
    'AVAXUSDT': [r'avalanche', r'\bAVAX\b'], 'LTCUSDT': [r'litecoin', r'\bLTC\b'],
    'TRXUSDT': [r'\bTRON\b'], 'NEARUSDT': [r'near protocol'],
    'HYPEUSDT': [r'hyperliquid'], 'SUIUSDT': [],
    'ZECUSDT': [r'zcash', r'\bZEC\b'],
}
MACRO_WORDS = re.compile(r'federal reserve|\bfed\b|\bcpi\b|inflation|\betf\b|\bsec\b|regulation|'
                         r'hack|exploit|lawsuit|stablecoin|tariff|interest rate', re.I)


def _hits(title, universe):
    """匹配新闻标题涉及的标的；易碰撞英文常用词仅认全大写或带 $ 前缀，避免误挂。"""
    hits = []
    if not title:
        return hits
    for s in universe:
        base = s[:-4] if s.endswith('USDT') else s
        pats = SYM_NAMES.get(s, [])
        matched = any(re.search(p, title, re.I) for p in pats)
        if not matched:
            if base.upper() in AMBIGUOUS_TICKERS:
                # 仅匹配全大写独立词、带引号/交易对后缀（如 NEARUSDT）或 $ticker（不匹配小写的 near-term / hype / linked）
                matched = bool(
                    re.search(r'(?<![A-Za-z0-9])' + re.escape(base.upper()) + r'(?:USDT|USDC|USD|PERP)?(?![A-Za-z0-9])', title)
                    or re.search(r'(?<![A-Za-z0-9])' + re.escape(base) + r'(?:USDT|USDC|USD|PERP)(?![A-Za-z0-9])', title, re.I)
                    or re.search(r'\$' + re.escape(base) + r'(?:USDT|USDC|USD|PERP)?(?![A-Za-z0-9])', title, re.I)
                )
            else:
                matched = bool(
                    re.search(r'(?<![A-Za-z0-9])' + re.escape(base) + r'(?:USDT|USDC|USD|PERP)?(?![A-Za-z0-9])', title, re.I)
                )
        if matched:
            hits.append(s)
    return hits


def _qvols(universe):
    out = {}
    ddir = get_data_dir()
    for sym in universe:
        p = ddir / 'eval' / f'klines-{sym}.json'
        if not p.exists():
            continue
        out[sym] = {int(r[0]) // DAY_MS: float(r[7]) for r in json.loads(p.read_text(encoding='utf-8'))['rows']}
    return out


def _is_gnews_pt_row(row: dict) -> bool:
    """识别受 Google News 美西自然日截断（07:00/08:00 UTC）影响的历史新闻记录。"""
    if row.get('source') == 'synthetic':
        return False
    if row.get('_feed') == 'gnews':
        return True
    q = str(row.get('query') or '')
    if q.startswith('kw:') or q in ('name', 'macro'):
        return True
    return False


def _shift_date_str(date_str: str, lag_days: int) -> str:
    if lag_days <= 0 or not date_str:
        return date_str
    try:
        dt = datetime.strptime(date_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
        d_int = int(dt.timestamp()) // 86400 + int(lag_days)
        return datetime.fromtimestamp(d_int * 86400, timezone.utc).strftime('%Y-%m-%d')
    except Exception:
        return date_str


class WorldData:
    def __init__(self, closes, universe, *, news_rows=(), reddit_rows=(), macro=None, chain=None,
                 fng=None, funding=None, qvol=None, aliased=False, btc_symbol='BTCUSDT',
                 macro_lag_days: int = 0, gnews_lag_days: int = 0,
                 strict_anon: bool = False, start_day: int | None = None):
        # aliased：币名已匿名化（不得向 AI 暴露反推真币基准）；strict_anon：启用虚拟相对日期
        self.aliased, self.btc_symbol = bool(aliased), btc_symbol
        self.strict_anon = bool(strict_anon)
        self.start_day = int(start_day) if start_day is not None else None
        self.macro_lag_days = max(0, int(macro_lag_days))
        self.gnews_lag_days = max(0, int(gnews_lag_days))
        self.closes, self.universe = closes, list(universe)
        self.qvol = qvol if qvol is not None else _qvols(universe)
        self.news = {}
        for r in news_rows:
            title = (r.get('title') or '').strip()
            d_raw = r.get('date')
            if not title or not d_raw:
                continue
            d_eff = _shift_date_str(d_raw, self.gnews_lag_days) if _is_gnews_pt_row(r) else d_raw
            self.news.setdefault(d_eff, []).append(r)
        self.reddit = {}
        for r in reddit_rows:
            title = (r.get('title') or '').strip()
            d_raw = r.get('date')
            if not title or not d_raw:
                continue
            self.reddit.setdefault(d_raw, []).append(r)
        self.macro = macro or {}
        self.chain = chain or {}
        self.fng = fng or {}
        self.funding = funding or {}

    @staticmethod
    def load(universe, news_jsonl=None):
        ddir = get_data_dir()
        news_dir = ddir / 'news'
        if news_jsonl is None and not news_dir.exists():
            print(f'[WorldData] 警告: 未找到新闻目录 {news_dir}（将仅产出量价特征；请检查 CHUMEN_DATA）', file=sys.stderr)
        rows = []
        seen_news: set[tuple[str, str]] = set()

        def _append_news(path: Path, feed_name: str):
            if not path.exists():
                return
            for line in path.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                title = (r.get('title') or '').strip()
                d_str = str(r.get('date') or '')
                if not title or not d_str:
                    continue
                k = (d_str, title.lower())
                if k in seen_news:
                    continue
                seen_news.add(k)
                r['_feed'] = feed_name
                rows.append(r)

        p = Path(news_jsonl) if news_jsonl else news_dir / 'gnews.jsonl'
        _append_news(p, 'gnews')
        for extra in ('gnews_kw.jsonl', 'gnews_2024.jsonl'):
            _append_news(news_dir / extra, 'gnews')
        _append_news(news_dir / 'binance_ann.jsonl', 'binance_ann')

        reddit = []
        seen_reddit: set[tuple[str, str]] = set()
        rp = news_dir / 'reddit.jsonl'
        if rp.exists():
            for line in rp.read_text(encoding='utf-8').splitlines():
                if not line.strip():
                    continue
                r = json.loads(line)
                title = (r.get('title') or '').strip()
                d_str = str(r.get('date') or '')
                if not title or not d_str:
                    continue
                k = (d_str, title.lower())
                if k in seen_reddit:
                    continue
                seen_reddit.add(k)
                reddit.append(r)

        macro = {}
        mp = news_dir / 'macro_fred.json'
        if mp.exists():
            macro = json.loads(mp.read_text(encoding='utf-8'))
        chain = {}
        cp = news_dir / 'chain.json'
        if cp.exists():
            chain = json.loads(cp.read_text(encoding='utf-8'))
        fng = {}
        gp = news_dir / 'fng.json'
        if gp.exists():
            for x in json.loads(gp.read_text(encoding='utf-8')).get('data', []):
                d = int(x['timestamp']) // 86400
                fng[d] = (x['value'], x.get('value_classification', ''))
        funding = {}
        fp = news_dir / 'funding.json'
        if fp.exists():
            funding = json.loads(fp.read_text(encoding='utf-8'))
        return dict(news_rows=rows, reddit_rows=reddit, macro=macro, chain=chain, fng=fng, funding=funding)

    def _day_label(self, d: int) -> str:
        if self.strict_anon and self.start_day is not None:
            return f'D{d - self.start_day + 1:03d}'
        return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')

    def facts(self, d, tick, *, active_universe=None):
        out = []
        uni = list(active_universe) if active_universe is not None else list(self.universe)
        day_real = datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')
        day = self._day_label(d)
        ret7_map, ret30_map, ram7_map = {}, {}, {}
        for sym in uni:
            c = self.closes.get(sym, {})
            if d not in c:
                continue
            px = float(c[d])
            if px <= 0:
                continue

            def add(metric, value, exp_h, ref='sim://klines', subj=sym):
                out.append(dict(id=f'{metric}:{subj}:{day}', subject=subj, metric=metric, value=str(value),
                                source='world', ref=ref, available=tick, expires=tick + exp_h))

            if (d - 1) in c and float(c[d - 1]) > 0:
                add('ret1d_pct', round((px / float(c[d - 1]) - 1) * 100, 2), 48)
            ret7_pct = None
            if (d - 7) in c and float(c[d - 7]) > 0:
                ret7_pct = (px / float(c[d - 7]) - 1) * 100
                ret7_map[sym] = ret7_pct
            ret30_pct = None
            if (d - 30) in c and float(c[d - 30]) > 0:
                ret30_pct = (px / float(c[d - 30]) - 1) * 100
                ret30_map[sym] = ret30_pct
                add('ret30d_pct', round(ret30_pct, 2), 48)
            # vol30_pct 与 dd30_pct 独立于 d-30 单日是否存在，避免单日停牌导致全部 30d 衍生指标归零
            vol30_pct = None
            rets = [float(c[d - i]) / float(c[d - i - 1]) - 1 for i in range(30)
                    if (d - i) in c and (d - i - 1) in c and float(c[d - i - 1]) > 0]
            if len(rets) >= 20:
                vol30_pct = round(st.pstdev(rets) * 100 * (365 ** 0.5), 1)
                add('vol30_pct', vol30_pct, 48)
            dd30_pct = None
            win_px = [float(c[d - i]) for i in range(30) if (d - i) in c and float(c[d - i]) > 0]
            if len(win_px) >= 2:
                hi = max(win_px)
                if hi > 0:
                    dd30_pct = round((px / hi - 1) * 100, 2)
                    add('dd30_pct', dd30_pct, 48)
            # 市场无关的标准化量价特征：风险调整动量、路径效率、波动率归一化回撤、相对放量
            if vol30_pct is not None:
                denom_vol = max(vol30_pct, 10.0)
                if ret7_pct is not None:
                    r7 = round(ret7_pct / denom_vol, 3)
                    ram7_map[sym] = r7
                    add('ram7', r7, 48)
                if ret30_pct is not None:
                    add('ram30', round(ret30_pct / denom_vol, 3), 48)
                if dd30_pct is not None:
                    daily_vol = max(vol30_pct / (365 ** 0.5), 0.5)
                    add('dd30_z', round(dd30_pct / daily_vol, 2), 48)
            if all((d - i) in c for i in range(15)):
                net = px - float(c[d - 14])
                path = sum(abs(float(c[d - i]) - float(c[d - i - 1])) for i in range(14))
                add('eff14', round(net / path, 3) if path > 0 else 0.0, 48)
            qs = self.qvol.get(sym, {})
            q = qs.get(d)
            if q is not None:
                # 即使成交额为 0.0 也必须显式产出，避免死币因缺失 qv24_musd 绕过流动性过滤
                add('qv24_musd', round(float(q) / 1e6, 1), 48)
            q30 = [qs[d - i] for i in range(30) if (d - i) in qs and qs[d - i] > 0]
            q7 = [qs[d - i] for i in range(7) if (d - i) in qs and qs[d - i] > 0]
            if len(q30) >= 20 and len(q7) >= 5:
                avg30 = sum(q30) / len(q30)
                if avg30 > 0:
                    add('qv_ratio', round((sum(q7) / len(q7)) / avg30, 2), 48)
            # 仅非匿名模式下输出单币资金费率（匿名模式下全池仅 BTC/ETH 有 funding 会暴露身份）
            if not self.aliased and sym in self.funding:
                end_ms = (d + 1) * DAY_MS - 1
                lo_ms = end_ms - 3 * DAY_MS
                rates = [float(r[1]) for r in self.funding[sym] if lo_ms < int(r[0]) <= end_ms]
                if rates:
                    add('funding_3d', round(sum(rates) / len(rates) * 100, 4), 48, ref='binance://funding')
        # 横截面风险调整动量排名（严格限定在当前可交易池 uni 内）
        if ram7_map:
            ranked_ram = sorted(ram7_map.items(), key=lambda kv: (-kv[1], kv[0]))
            n_ram = len(ranked_ram)
            for idx, (sym, _) in enumerate(ranked_ram, 1):
                out.append(dict(id=f'cs_rank_ram7:{sym}:{day}', subject=sym, metric='cs_rank_ram7',
                                value=f'{idx}/{n_ram}', source='world', ref='sim://klines',
                                available=tick, expires=tick + 48))
        # 全市场广度与横截面体制特征（供总仓位与市场状态判断）
        if ret7_map:
            r7_vals = list(ret7_map.values())
            breadth7 = round(100.0 * sum(1 for v in r7_vals if v > 0) / len(r7_vals), 1)
            out.append(dict(id=f'breadth_7d_pct:{day}', subject='MARKET', metric='breadth_7d_pct',
                            value=str(breadth7), source='world', ref='sim://klines',
                            available=tick, expires=tick + 48))
            out.append(dict(id=f'mkt_median_ret7d_pct:{day}', subject='MARKET', metric='mkt_median_ret7d_pct',
                            value=str(round(st.median(r7_vals), 2)), source='world', ref='sim://klines',
                            available=tick, expires=tick + 48))
            if len(r7_vals) >= 2:
                out.append(dict(id=f'mkt_dispersion_7d_pct:{day}', subject='MARKET', metric='mkt_dispersion_7d_pct',
                                value=str(round(st.stdev(r7_vals), 2)), source='world', ref='sim://klines',
                                available=tick, expires=tick + 48))
        if ret30_map:
            r30_vals = list(ret30_map.values())
            breadth30 = round(100.0 * sum(1 for v in r30_vals if v > 0) / len(r30_vals), 1)
            out.append(dict(id=f'breadth_30d_pct:{day}', subject='MARKET', metric='breadth_30d_pct',
                            value=str(breadth30), source='world', ref='sim://klines',
                            available=tick, expires=tick + 48))
        # 宏观（FRED 日度，从 macro_lag_days 起往前找最近一个可用交易日，防发布滞后前视）
        for k, series in self.macro.items():
            for back in range(self.macro_lag_days, self.macro_lag_days + 6):
                ks = str(d - back)
                v = series[ks] if ks in series else series.get(d - back)   # 不能用 or：值为 0 时会被误判为缺失
                if v is not None:
                    out.append(dict(id=f'macro_{k}:{day}', subject='MARKET', metric=f'macro_{k}',
                                    value=str(round(float(v), 2)), source='world', ref=f'FRED:{k}',
                                    available=tick, expires=tick + 72))
                    break
        # 链上：TVL / 稳定币总市值（十亿美元）
        for k, label in (('tvl', 'tvl_busd'), ('stablecoin', 'stablecoin_busd')):
            series = self.chain.get(k) or {}
            for back in range(0, 6):
                ks = str(d - back)
                v = series[ks] if ks in series else series.get(d - back)   # 不能用 or：值为 0 时会被误判为缺失
                if v is not None:
                    out.append(dict(id=f'{label}:{day}', subject='MARKET', metric=label,
                                    value=str(round(float(v) / 1e9, 2)), source='world', ref=f'defillama:{k}',
                                    available=tick, expires=tick + 72))
                    break
        # 恐慌贪婪（支持最多回溯 3 天前向填充防单日接口缺口）
        for back in range(0, 4):
            if (d - back) in self.fng:
                v, cls = self.fng[d - back]
                out.append(dict(id=f'fng:{day}', subject='MARKET', metric='fng', value=f'{v} ({cls})',
                                source='world', ref='alternative.me/fng', available=tick, expires=tick + 72))
                break
        # 新闻（当天可见的，按 fact id 去重防同标题多链接碰撞）
        emitted_ids: set[str] = set()
        for r in self.news.get(day_real, []):
            title = (r.get('title') or '').strip()[:900]
            if not title:
                continue
            h = sha1(title.encode()).hexdigest()[:8]
            ref = (r.get('link') or r.get('url') or 'news')[:1000]
            hits = _hits(title, uni)
            for s in hits:
                fid = f'news:{s}:{day}:{h}'
                if fid in emitted_ids:
                    continue
                emitted_ids.add(fid)
                out.append(dict(id=fid, subject=s, metric='news', value=title,
                                source='world', ref=ref, available=tick, expires=tick + 72))
            if not hits and MACRO_WORDS.search(title):
                fid = f'macro:{day}:{h}'
                if fid in emitted_ids:
                    continue
                emitted_ids.add(fid)
                out.append(dict(id=fid, subject='MARKET', metric='macro_news', value=title,
                                source='world', ref=ref, available=tick, expires=tick + 72))
        # Reddit 帖子（按分数取前 40 条/天，挂提到的币；没提到任何币的不要）
        rr = sorted(self.reddit.get(day_real, []), key=lambda x: -int(x.get('score') or 0))[:40]
        for r in rr:
            title = (r.get('title') or '').strip()[:400]
            if not title:
                continue
            h = sha1(title.encode()).hexdigest()[:8]
            hits = _hits(title, uni)
            val = f"{title} [r/{r.get('sub')} score={r.get('score')} comments={r.get('num_comments')}]"
            ref = (r.get('link') or r.get('url') or 'reddit')[:1000]
            for s in hits:
                fid = f'reddit:{s}:{day}:{h}'
                if fid in emitted_ids:
                    continue
                emitted_ids.add(fid)
                out.append(dict(id=fid, subject=s, metric='reddit', value=val[:900],
                                source='world', ref=ref, available=tick, expires=tick + 72))
        return out
