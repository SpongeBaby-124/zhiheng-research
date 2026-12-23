"""楚门的股市的干预层：改价格路径 + 配套人造新闻 + 可选匿名化（防 AI 靠记忆认出真币）。

用法示例（scenario dict）：
  {"price_paths": [{"symbol": "ETHUSDT", "day": 20250, "levels": [1.0, 1.15, 1.35, 1.6, 1.5, 1.45, 1.2]},
                   {"symbol": "SOLUSDT", "day": 20250, "levels": [1.0, 0.85, 0.7, 0.55]}],
   "synthetic_news": true,
   "alias": true}

levels 是相对原始收盘价的“水平倍数”，从 day 开始逐日套用；超出 levels 长度的部分沿用最后一个倍数。
synthetic_news 会按每条 price_path 的方向与幅度自动生成 1-3 条配套标题（模板 + 确定性随机）。
alias=True 把币名换成随机代码（如 X7QUSDT），并把新闻/Reddit 标题里的真名替换掉，避免 AI 用记忆作弊。
"""
from __future__ import annotations

import random
import re
from hashlib import sha1

PUMP_TEMPLATES = [
    '{name} 宣布与大型支付机构合作，市场预期流动性将显著改善',
    '{name} 链上出现大额转入交易所前地址的买盘，24 小时净流入创月内新高',
    '{name} 生态核心项目完成新一轮融资，社区情绪升温',
    '{name} 基金会公告解锁延期，短期抛压预期下降',
    '{name} 技术升级测试网即将上线，链上活跃地址数连续三日上升',
]
DUMP_TEMPLATES = [
    '{name} 遭安全团队警告存在合约漏洞，交易所暂停充值',
    '{name} 团队钱包向交易所转入大额代币，市场担忧抛售',
    '{name} 核心贡献者宣布离职，社区对后续开发产生疑虑',
    '{name} 做市商撤出流动性，订单簿出现明显缺口',
    '{name} 监管机构对相关项目展开问询，相关交易对成交放大',
]
MACRO_TEMPLATES = [
    '美联储官员讲话偏鹰，风险资产普遍承压',
    '美国 CPI 数据高于预期，市场下调降息押注',
    '加密相关 ETF 出现单日净流出，资金转向现金',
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


def anonymize(closes, news_rows, universe, reddit_rows=()):
    """返回 (new_closes, new_news, new_reddit, new_universe, mapping)。标题里替换真名/代号。"""
    m = alias_map(universe)
    name_pairs = []
    for real, alias in m.items():
        base = real[:-4]
        name_pairs.append((base, alias[:-4]))
        name_pairs.append((base.lower(), alias[:-4].lower()))
    # 额外常见全名
    full = {'BTC': 'Bitcoin', 'ETH': 'Ethereum', 'SOL': 'Solana', 'XRP': 'XRP', 'BNB': 'BNB', 'DOGE': 'Dogecoin',
            'ADA': 'Cardano', 'LINK': 'Chainlink', 'AVAX': 'Avalanche', 'LTC': 'Litecoin', 'TRX': 'TRON',
            'NEAR': 'NEAR', 'HYPE': 'Hyperliquid', 'SUI': 'SUI', 'ZEC': 'Zcash'}
    for base, fullname in full.items():
        if base + 'USDT' in m and base + 'USDT' not in ('SUIUSDT', 'XRPUSDT', 'BNBUSDT', 'NEARUSDT'):
            name_pairs.append((fullname, m[base + 'USDT'][:-4]))

    def rewrite(text):
        for a, b in name_pairs:
            text = re.sub(r'\b' + re.escape(a) + r'\b', b, text)
        return text

    new_closes = {m[k]: v for k, v in closes.items() if k in m}
    new_rows = []
    for r in news_rows:
        r2 = dict(r); r2['title'] = rewrite(r.get('title', ''))
        new_rows.append(r2)
    new_reddit = []
    for r in reddit_rows:
        r2 = dict(r); r2['title'] = rewrite(r.get('title', ''))
        new_reddit.append(r2)
    return new_closes, new_rows, new_reddit, [m[x] for x in universe if x in m], m


def _day_str(day_int):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(day_int * 86400, timezone.utc).strftime('%Y-%m-%d')
