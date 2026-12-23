"""楚门的股市的干预层：改价格路径 + 配套人造新闻 + 可选匿名化（防 AI 靠记忆认出真币）。

用法示例（scenario dict）：
  {"price_paths": [{"symbol": "ETHUSDT", "day": 20250, "levels": [1.0, 1.15, 1.35, 1.6, 1.5, 1.45, 1.2]},
                   {"symbol": "SOLUSDT", "day": 20250, "levels": [1.0, 0.85, 0.7, 0.55]}],
   "synthetic_news": true,
   "alias": true}

levels 是相对原始收盘价的“水平倍数”，从 day 开始逐日套用；超出 levels 长度的部分沿用最后一个倍数。
synthetic_news 会按每条 price_path 的方向与幅度自动生成 1-3 条配套标题（模板 + 确定性随机）。
alias=True 把币名换成随机代码（如 X7QUSDT），并把新闻/Reddit 标题、链接、版块名里的真名替换掉，避免 AI 用记忆作弊。
"""
from __future__ import annotations

import random
import re
from hashlib import sha1

# 合成新闻模板统一用英文：真实新闻源以英文为主，中文模板会让 AI 一眼识破这是人工干预
PUMP_TEMPLATES = [
    '{name} announces partnership with major payments provider, market expects improved liquidity',
    '{name} on-chain data shows large outflows from exchanges, 24h net inflow hits monthly high',
    '{name} ecosystem project closes new funding round as community sentiment improves',
    '{name} foundation delays token unlock, near-term selling pressure expected to ease',
    '{name} testnet upgrade nears launch as active addresses rise for three straight days',
]
DUMP_TEMPLATES = [
    '{name} flagged by security researchers over contract vulnerability, exchanges pause deposits',
    '{name} team wallet moves large token balance to exchange, traders fear heavy selling',
    '{name} core contributor announces departure, community questions future development',
    '{name} market makers pull liquidity, order book shows visible gaps',
    '{name} draws regulatory inquiry, related trading pairs see volume spike',
]
MACRO_TEMPLATES = [
    'Fed officials sound hawkish, risk assets under pressure',
    'US CPI comes in above expectations, markets scale back rate cut bets',
    'Crypto-linked ETFs see single-day net outflows as investors rotate to cash',
]


def apply_price_paths(closes, paths):
    """就地修改 closes[sym][day]（字符串价格），返回生效的 day 范围便于记录。"""
    log = []
    for spec in paths or []:
        sym = spec['symbol']; d0 = int(spec['day']); levels = [float(x) for x in spec['levels']]
        c = closes.get(sym)
        if not c:
            continue
        first, last = None, None
        for day in sorted(c):
            if day < d0:
                continue
            lvl = levels[min(day - d0, len(levels) - 1)]
            c[day] = str(float(c[day]) * lvl)
            first = first or day; last = day
        log.append(dict(symbol=sym, from_day=d0, levels=levels, first_day=first, last_day=last))
    return log


def synthetic_news(paths_log, *, seed=42, start_day=0):
    """为每条价格干预生成配套标题（方向由 levels 首末决定）。返回 gnews 同格式行。"""
    rnd = random.Random(seed)
    rows = []
    for p in paths_log:
        lv = p['levels']; sign = lv[-1] - lv[0]
        key = p['symbol'].replace('USDT', '')
        ts = p['from_day'] * 86400
        if sign > 0.05:
            tpls = rnd.sample(PUMP_TEMPLATES, k=min(2, len(PUMP_TEMPLATES)))
        elif sign < -0.05:
            tpls = rnd.sample(DUMP_TEMPLATES, k=min(2, len(DUMP_TEMPLATES)))
        else:
            tpls = []
        if not tpls:
            tpls = [rnd.choice(PUMP_TEMPLATES if sign >= 0 else DUMP_TEMPLATES)]
        for i, t in enumerate(tpls):
            title = t.format(name=key)
            rows.append(dict(date=_day_str(p['from_day'] + i // 2), ts=int((ts + i * 3600 * 6) * 1000),
                             title=title, source='synthetic', query='synthetic', link='https://news.google.com/rss/articles/' + sha1(title.encode()).hexdigest()[:16]))
        # 幅度大时配一条宏观
        if abs(sign) >= 0.4:
            title = rnd.choice(MACRO_TEMPLATES)
            rows.append(dict(date=_day_str(p['from_day']), ts=int(ts * 1000), title=title,
                             source='synthetic', query='synthetic_macro', link='https://news.google.com/rss/articles/' + sha1(title.encode()).hexdigest()[:16]))
    return rows


def make_fake_coins(specs, closes, last_day, *, seed=1000):
    """伪造币种：从 spec.day-90 起生成随机游走价格 + levels 路径，返回 (closes新增, qvol, 路径log)。

    spec: {symbol, base_price, day, levels:[...], vol:0.04, qv_usd: 2e6}
    """
    import math
    added, qvol, log = {}, {}, []
    for i, spec in enumerate(specs or []):
        sym = spec['symbol']; base = float(spec.get('base_price', 1.0)); day = int(spec['day'])
        levels = [float(x) for x in (spec.get('levels') or [1.0])]
        noise = float(spec.get('vol', 0.04)); qv0 = float(spec.get('qv_usd', 2e6))
        rnd = random.Random(spec.get('seed', seed + i))
        start = day - 90
        cum = 0.0; series = {}
        for d in range(start, last_day + 1):
            cum += rnd.gauss(0, noise)
            lvl = levels[min(d - day, len(levels) - 1)] if d >= day else 1.0
            series[d] = str(round(base * math.exp(cum) * lvl, 6))
        qvol[sym] = {d: qv0 * (0.8 + 0.4 * rnd.random()) for d in series}
        added[sym] = series
        log.append(dict(symbol=sym, from_day=day, levels=levels, fake=True, base_price=base))
    return added, qvol, log


def alias_map(universe, seed=7):
    """真实 symbol -> 匿名 symbol（保留 USDT 结尾）。"""
    rnd = random.Random(seed)
    used = set(); out = {}
    for s in sorted(universe):
        base = s[:-4] if s.endswith('USDT') else s
        while True:
            code = ''.join(rnd.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(4))
            a = code + 'USDT'
            if a not in used:
                used.add(a); break
        out[s] = a
    return out


# 常见币种的英文全名 / 中文名；匿名化时一并替换成匿名代号
FULL_NAMES = {
    'BTC': ['Bitcoin', '比特币'], 'ETH': ['Ethereum', 'Ether', '以太坊'], 'SOL': ['Solana', '索拉纳'],
    'XRP': ['Ripple', '瑞波币'], 'BNB': ['Binance Coin', 'BNB Chain', '币安币'],
    'DOGE': ['Dogecoin', '狗狗币'], 'ADA': ['Cardano', '卡尔达诺'], 'LINK': ['Chainlink'],
    'AVAX': ['Avalanche'], 'LTC': ['Litecoin', '莱特币'], 'TRX': ['TRON'],
    'NEAR': ['NEAR Protocol'], 'HYPE': ['Hyperliquid'], 'SUI': [], 'ZEC': ['Zcash', '大零币'],
}


def _anon_ref(prefix, text):
    """把原始链接换成不含真实币名/域名的确定性匿名引用。"""
    return f'{prefix}://' + sha1((text or '').encode('utf-8')).hexdigest()[:16]


def anonymize(closes, news_rows, universe, reddit_rows=()):
    """返回 (new_closes, new_news, new_reddit, new_universe, mapping)。

    标题、链接、Reddit 版块名里的真名/代号全部替换；英文大小写不敏感，并按词长从长到短替换。
    """
    m = alias_map(universe)
    name_pairs = []
    for real, alias in m.items():
        base = real[:-4] if real.endswith('USDT') else real
        code = alias[:-4]
        name_pairs.append((base, code))
        for full in FULL_NAMES.get(base, []):
            name_pairs.append((full, code))
    # 先替换长词，避免 "Bitcoin Cash"/"NEAR Protocol" 被短词截断
    name_pairs.sort(key=lambda p: -len(p[0]))
    compiled = []
    for a, b in name_pairs:
        if re.search(r'[A-Za-z0-9]', a):
            pat = re.compile(r'(?<![A-Za-z0-9])' + re.escape(a) + r'(?![A-Za-z0-9])', re.IGNORECASE)
        else:
            pat = re.compile(re.escape(a))   # 中文名无词边界，直接字面替换
        compiled.append((pat, b))

    def rewrite(text):
        for pat, b in compiled:
            text = pat.sub(b, text or '')
        return text

    new_closes = {m[k]: v for k, v in closes.items() if k in m}
    new_rows = []
    for r in news_rows:
        r2 = dict(r); r2['title'] = rewrite(r.get('title', ''))
        for key in ('link', 'url'):
            if r2.get(key):
                r2[key] = _anon_ref('news', r2[key])
        new_rows.append(r2)
    new_reddit = []
    for r in reddit_rows:
        r2 = dict(r); r2['title'] = rewrite(r.get('title', ''))
        if r2.get('sub'):
            r2['sub'] = rewrite(r2['sub'])
        for key in ('link', 'url'):
            if r2.get(key):
                r2[key] = _anon_ref('reddit', r2[key])
        new_reddit.append(r2)
    return new_closes, new_rows, new_reddit, [m[x] for x in universe if x in m], m


def _day_str(day_int):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(day_int * 86400, timezone.utc).strftime('%Y-%m-%d')
