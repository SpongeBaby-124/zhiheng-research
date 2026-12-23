"""楚门的股市的输入层：市场派生指标 + 新闻标题 + 资金费率 + 恐慌贪婪 + 宏观。

全部产出为 Fact 行（dict），subject 必须在 mandate.universe 内：
  market: ret1d_pct / ret30d_pct / vol30_pct / dd30_pct / qv24_musd
  funding: funding_3d（BTC/ETH 有数据）
  fng:    fng（subject='MARKET'，全市场情绪；宏观/TVL/稳定币/macro_news 同样挂 MARKET）
  news:   news（标题，每条挂在标题提到的币上；没提到任何成分币的宏观新闻挂 BTCUSDT 用 macro_news）
"""
import json
import re
import statistics as st
from datetime import datetime, timezone
from hashlib import sha1
import os
from pathlib import Path

DAY_MS = 86_400_000
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get('CHUMEN_DATA', str(ROOT.parent / 'data')))

SYM_NAMES = {
    'BTCUSDT': [r'bitcoin', r'\bBTC\b'], 'ETHUSDT': [r'ethereum', r'\bETH\b'],
    'SOLUSDT': [r'solana', r'\bSOL\b'], 'XRPUSDT': [r'\bXRP\b', r'ripple'],
    'BNBUSDT': [r'\bBNB\b'], 'DOGEUSDT': [r'dogecoin', r'\bDOGE\b'],
    'ADAUSDT': [r'cardano', r'\bADA\b'], 'LINKUSDT': [r'chainlink', r'\bLINK\b'],
    'AVAXUSDT': [r'avalanche', r'\bAVAX\b'], 'LTCUSDT': [r'litecoin', r'\bLTC\b'],
    'TRXUSDT': [r'\bTRON\b', r'\bTRX\b'], 'NEARUSDT': [r'near protocol', r'\bNEAR\b'],
    'HYPEUSDT': [r'hyperliquid', r'\bHYPE\b'], 'SUIUSDT': [r'\bSUI\b'],
    'ZECUSDT': [r'zcash', r'\bZEC\b'],
}
MACRO_WORDS = re.compile(r'federal reserve|\bfed\b|\bcpi\b|inflation|\betf\b|\bsec\b|regulation|'
                         r'hack|exploit|lawsuit|stablecoin|tariff|interest rate', re.I)


def _hits(title, universe):
    hits = []
    for s in universe:
        base = s[:-4] if s.endswith('USDT') else s
        pats = SYM_NAMES.get(s, [])
        if any(re.search(p, title, re.I) for p in pats) or re.search(r'\b' + re.escape(base) + r'\b', title, re.I):
            hits.append(s)
    return hits


def _qvols(universe):
    out = {}
    for sym in universe:
        p = DATA_DIR / 'eval' / f'klines-{sym}.json'
        if not p.exists():
            continue
        out[sym] = {int(r[0]) // DAY_MS: float(r[7]) for r in json.loads(p.read_text(encoding='utf-8'))['rows']}
    return out


class WorldData:
    def __init__(self, closes, universe, *, news_rows=(), reddit_rows=(), macro=None, chain=None,
                 fng=None, qvol=None, aliased=False, btc_symbol='BTCUSDT'):
        # aliased：币名已匿名化（此时不得向 AI 暴露任何能反推出真实币的基准）；btc_symbol：BTC 对应的（可能已匿名的）代号
        self.aliased, self.btc_symbol = bool(aliased), btc_symbol
        self.closes, self.universe = closes, universe
        self.qvol = qvol if qvol is not None else _qvols(universe)
        self.news = {}
        for r in news_rows:
            self.news.setdefault(r['date'], []).append(r)
        self.reddit = {}
        for r in reddit_rows:
            self.reddit.setdefault(r['date'], []).append(r)
        self.macro = macro or {}
        self.chain = chain or {}
        self.fng = fng or {}

    @staticmethod
    def load(universe, news_jsonl=None):
        rows = []
        p = Path(news_jsonl) if news_jsonl else DATA_DIR / 'news' / 'gnews.jsonl'
        if p.exists():
            rows += [json.loads(l) for l in p.read_text(encoding='utf-8').splitlines() if l.strip()]
        for extra in ('gnews_kw.jsonl', 'gnews_2024.jsonl'):
            ep = DATA_DIR / 'news' / extra
            if ep.exists():
                rows += [json.loads(l) for l in ep.read_text(encoding='utf-8').splitlines() if l.strip()]
        ann = DATA_DIR / 'news' / 'binance_ann.jsonl'
        if ann.exists():
            rows += [json.loads(l) for l in ann.read_text(encoding='utf-8').splitlines() if l.strip()]
        reddit = []
        rp = DATA_DIR / 'news' / 'reddit.jsonl'
        if rp.exists():
            reddit = [json.loads(l) for l in rp.read_text(encoding='utf-8').splitlines() if l.strip()]
        macro = {}
        mp = DATA_DIR / 'news' / 'macro_fred.json'
        if mp.exists():
            macro = json.loads(mp.read_text(encoding='utf-8'))
        chain = {}
        cp = DATA_DIR / 'news' / 'chain.json'
        if cp.exists():
            chain = json.loads(cp.read_text(encoding='utf-8'))
        fng = {}
        gp = DATA_DIR / 'news' / 'fng.json'
        if gp.exists():
            for x in json.loads(gp.read_text(encoding='utf-8')).get('data', []):
                d = int(x['timestamp']) // 86400
                fng[d] = (x['value'], x.get('value_classification', ''))
        return dict(news_rows=rows, reddit_rows=reddit, macro=macro, chain=chain, fng=fng)

    def facts(self, d, tick):
        out = []
        day = datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')
        for sym in self.universe:
            c = self.closes.get(sym, {})
            if d not in c:
                continue
            px = float(c[d])

            def add(metric, value, exp_h, ref='sim://klines'):
                out.append(dict(id=f'{metric}:{sym}:{day}', subject=sym, metric=metric, value=str(value),
                                source='world', ref=ref, available=tick, expires=tick + exp_h))

            if (d - 1) in c:
                add('ret1d_pct', round((px / float(c[d - 1]) - 1) * 100, 2), 48)
            if (d - 30) in c:
                add('ret30d_pct', round((px / float(c[d - 30]) - 1) * 100, 2), 48)
                rets = [float(c[d - i]) / float(c[d - i - 1]) - 1 for i in range(30) if (d - i - 1) in c]
                if len(rets) >= 20:
                    add('vol30_pct', round(st.pstdev(rets) * 100 * (365 ** 0.5), 1), 48)
                hi = max(float(c[d - i]) for i in range(30) if (d - i) in c)
                add('dd30_pct', round((px / hi - 1) * 100, 2), 48)
            q = self.qvol.get(sym, {}).get(d)
            if q:
                add('qv24_musd', round(q / 1e6, 1), 48)
        # 宏观（FRED 日度，往前找最近一个可用交易日）
        for k, series in self.macro.items():
            for back in range(0, 6):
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
        # 恐慌贪婪
        if d in self.fng:
            v, cls = self.fng[d]
            out.append(dict(id=f'fng:{day}', subject='MARKET', metric='fng', value=f'{v} ({cls})',
                            source='world', ref='alternative.me/fng', available=tick, expires=tick + 72))
        # 新闻（当天发布的）
        for r in self.news.get(day, []):
            title = r['title'][:900]
            h = sha1(title.encode()).hexdigest()[:8]
            hits = _hits(title, self.universe)
            for s in hits:
                out.append(dict(id=f'news:{s}:{day}:{h}', subject=s, metric='news', value=title,
                                source='world', ref=(r.get('link') or r.get('url') or 'news')[:1000],
                                available=tick, expires=tick + 72))
            if not hits and MACRO_WORDS.search(title):
                out.append(dict(id=f'macro:{day}:{h}', subject='MARKET', metric='macro_news', value=title,
                                source='world', ref=(r.get('link') or 'news')[:1000],
                                available=tick, expires=tick + 72))
        # Reddit 帖子（按分数取前 40 条/天，挂提到的币；没提到任何币的不要）
        rr = sorted(self.reddit.get(day, []), key=lambda x: -int(x.get('score') or 0))[:40]
        for r in rr:
            title = (r.get('title') or '')[:400]
            if not title:
                continue
            h = sha1(title.encode()).hexdigest()[:8]
            hits = _hits(title, self.universe)
            val = f"{title} [r/{r.get('sub')} score={r.get('score')} comments={r.get('num_comments')}]"
            for s in hits:
                out.append(dict(id=f'reddit:{s}:{day}:{h}', subject=s, metric='reddit', value=val[:900],
                                source='world', ref=(r.get('link') or 'reddit')[:1000],
                                available=tick, expires=tick + 72))
        return out
