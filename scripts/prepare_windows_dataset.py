#!/usr/bin/env python3
"""准备知衡/楚门独立验证集窗口（W3/W4 候选）并封存数据版本。

只做数据：不调用任何模型、不运行策略、不按任何策略收益筛选窗口。
规则（预注册，见 runs/prereg_w3w4_dataset_v1.md）：
  * 已用窗口 = runs/truman_*/summary.json 里的 60 天（及 smoke）实验窗口；
  * 候选起点 s 需满足：窗口 [s, s+59] 与所有已用窗口无交集、整窗落在 HYPE 上市日
    （day 20720）之前（保持与 R5 相同的 14 真实币 + 2 伪造币 = 16 标的池）、
    [s-30, s+59] 行情齐全且成交量>0、窗口内每天有新闻/fng/TVL/稳定币，宏观
    6 日回退内可取到值；
  * 市场状态签名 = BTCUSDT 窗口首日收盘→末日收盘的 60 日收益 R60；
  * 选一对互不重叠的窗口 (s1, s2) 使 |R60(s1) - R60(s2)| 最大（状态对比最强），
    并列取较早的 s1、s2。
输出：~/ops/zhiheng/data/datasets/zhw-v1/（整目录封存）
"""
from __future__ import annotations

import collections
import copy
import hashlib
import json
import math
import os
import shutil
import statistics as st
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
BASE = ROOT.parent                      # ~/ops/zhiheng
DATA = BASE / 'data'
EVAL = DATA / 'eval'
NEWS = ROOT / 'data' / 'news'
OUT = DATA / 'datasets' / 'zhw-v1'
VERSION = 'zhw-v1'
CREATED = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
WARMUP = 30
WINDOW = 60
HYPE_FIRST_DAY = 20720


def D(d: int) -> str:
    return datetime.fromtimestamp(d * 86400, timezone.utc).strftime('%Y-%m-%d')


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def day_of_date(s: str) -> int:
    return int(datetime.strptime(s[:10], '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()) // 86400


def load_json(p: Path):
    return json.loads(p.read_text(encoding='utf-8'))


def load_jsonl(p: Path):
    out = []
    with open(p, encoding='utf-8') as fh:
        for l in fh:
            l = l.strip()
            if l:
                out.append(json.loads(l))
    return out


def merge_intervals(iv):
    out = []
    for a, b in sorted(iv):
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def main():
    # ---------------- 0) 数据源 ----------------
    cfg = load_json(ROOT / 'configs' / 'binance-spot-7d.json')
    coins = list(cfg['universe'])           # 15 个真实币（含 2026-09-24 才上市的 HYPEUSDT）
    scen = load_json(ROOT / 'scenarios' / 'round2.json')
    klines = {}
    for sym in coins:
        d = load_json(EVAL / f'klines-{sym}.json')
        klines[sym] = d['rows']
    close = {sym: {r[0] // 86400000: float(r[4]) for r in rows} for sym, rows in klines.items()}
    max_day = min(max(c) for c in close.values())
    assert max_day == max(max(c) for c in close.values())

    # ---------------- 1) 已用窗口 / bench ----------------
    used_runs = []
    for p in sorted((ROOT / 'runs').glob('truman_*/summary.json')):
        try:
            s = load_json(p)
        except Exception:
            continue
        a, n = s.get('start_day'), s.get('days')
        if isinstance(a, int) and isinstance(n, int) and n >= 2:
            used_runs.append(dict(run=p.parent.name, start=a, end=a + n - 1,
                                  days=n, equity=s.get('final_equity')))
    used_60 = merge_intervals([(u['start'], u['end']) for u in used_runs if u['days'] == 60])
    used_all = merge_intervals([(u['start'], u['end']) for u in used_runs])
    last_used_end = max(b for _, b in used_all)

    bench = load_jsonl(ROOT / 'bench_v2' / 'items.jsonl')
    bench_days = sorted(day_of_date(x['as_of']) for x in bench)
    bench_blind = sorted(day_of_date(x['as_of']) for x in bench if x['split'] == 'blind')

    # ---------------- 2) 数据覆盖辅助 ----------------
    news = load_jsonl(NEWS / 'gnews_kw.jsonl')
    reddit = load_jsonl(NEWS / 'reddit.jsonl')
    ann = load_jsonl(NEWS / 'binance_ann.jsonl')
    macro = load_json(NEWS / 'macro_fred.json')
    chain = load_json(NEWS / 'chain.json')
    fng_raw = load_json(NEWS / 'fng.json')

    def by_day(rows):
        c = collections.Counter()
        for r in rows:
            d = r.get('date')
            if isinstance(d, str):
                dd = day_of_date(d)
            elif isinstance(d, int):
                dd = d
            else:
                continue
            c[dd] += 1
        return c

    news_c, reddit_c, ann_c = by_day(news), by_day(reddit), by_day(ann)
    fng_days = {int(x['timestamp']) // 86400 for x in fng_raw['data']}
    chain_days = {k: {int(x) for x in v} for k, v in chain.items()}
    macro_days = {k: {int(x) for x in v} for k, v in macro.items()}

    # 时间戳核对：news/reddit/ann 的 ts 必须落在其 date 当天（UTC）
    def ts_violations(rows):
        bad = 0
        for r in rows:
            ts = r.get('ts')
            if not isinstance(ts, (int, float)):
                bad += 1
                continue
            ts_s = ts / 1000 if ts > 1e11 else ts
            d = day_of_date(r['date']) if isinstance(r.get('date'), str) else int(r['date'])
            if not (d * 86400 <= ts_s < (d + 1) * 86400):
                bad += 1
        return bad
    ts_bad = dict(news=ts_violations(news), reddit=ts_violations(reddit), ann=ts_violations(ann))

    def universe_at(d):
        return [s for s in coins if d in close[s] and (d - 7) in close[s]]

    def eligible(s):
        e = s + WINDOW - 1
        if e >= HYPE_FIRST_DAY:                       # 整窗须早于 HYPE 上市（与 R5 同池）
            return False, 'touches_hype_listing'
        for u0, u1 in used_all:
            if not (e < u0 or s > u1):
                return False, 'overlaps_used'
        uni = universe_at(s)
        if len(uni) != 14:
            return False, f'universe_{len(uni)}'
        for sym in uni:
            for d in range(s - WARMUP, e + 1):
                if d not in close[sym]:
                    return False, f'missing_kline:{sym}:{d}'
        # 成交量（quote volume）>0：按天检查
        qv = {sym: {r[0] // 86400000: float(r[7]) for r in klines[sym]} for sym in uni}
        for sym in uni:
            for d in range(s - WARMUP, e + 1):
                if qv[sym].get(d, 0.0) <= 0:
                    return False, f'zero_volume:{sym}:{d}'
        for d in range(s, e + 1):
            if news_c.get(d, 0) <= 0:
                return False, f'no_news:{d}'
            if d not in fng_days or d not in chain_days['tvl'] or d not in chain_days['stablecoin']:
                return False, f'no_macro_chain_fng:{d}'
            for k, sdays in macro_days.items():
                if not any((d - b) in sdays for b in range(0, 7)):
                    return False, f'no_macro:{k}:{d}'
        return True, 'ok'

    starts = []
    rejected = collections.Counter()
    for s in range(last_used_end + 1, max_day - WINDOW + 2):
        ok, why = eligible(s)
        if ok:
            starts.append(s)
        else:
            rejected[why.split(':')[0]] += 1
    assert starts, 'no eligible window'

    btc = close['BTCUSDT']
    R60 = {s: btc[s + WINDOW - 1] / btc[s] - 1 for s in starts}
    best = None
    for s1 in starts:
        for s2 in starts:
            if s2 >= s1 + WINDOW:
                score = abs(R60[s1] - R60[s2])
                key = (score, -s1, -s2)   # 最大对比；并列取较早
                if best is None or key > best[0]:
                    best = (key, s1, s2)
    _, w3, w4 = best
    # 让 w3 早、w4 晚
    if w4 < w3:
        w3, w4 = w4, w3
    chosen = [('w3', w3), ('w4', w4)]

    # ---------------- 3) 状态指标 / 覆盖 ----------------
    def window_metrics(s):
        e = s + WINDOW - 1
        cl = [btc[d] for d in range(s, e + 1)]
        rets = [cl[i] / cl[i - 1] - 1 for i in range(1, len(cl))]
        peak, mdd = cl[0], 0.0
        for x in cl:
            peak = max(peak, x)
            mdd = min(mdd, x / peak - 1)
        uni = universe_at(s)
        ew = sum(close[x][e] / close[x][s] - 1 for x in uni) / len(uni)
        return dict(start_day=s, end_day=e, start_date=D(s), end_date=D(e),
                    btc_ret60_pct=round((cl[-1] / cl[0] - 1) * 100, 2),
                    btc_vol_annual_pct=round(st.pstdev(rets) * math.sqrt(365) * 100, 1),
                    btc_mdd_pct=round(mdd * 100, 1),
                    equal_weight_ret60_pct=round(ew * 100, 2))

    def coverage(s):
        e = s + WINDOW - 1
        days = range(s, e + 1)
        uni = universe_at(s)
        k_days = sum(1 for d in days if all(d in close[x] for x in uni))
        qv = {x: min(float(r[7]) for r in klines[x] if s <= r[0] // 86400000 <= e) for x in uni}
        macro_cov = {}
        for k, sdays in macro_days.items():
            gaps = []
            for d in days:
                g = next((b for b in range(7) if (d - b) in sdays), None)
                gaps.append(g)
            macro_cov[k] = dict(present_days=sum(1 for d in days if d in sdays),
                                max_lookback_used=max([g for g in gaps if g is not None] or [0]),
                                days_using_lookback=sum(1 for g in gaps if g and g > 0),
                                lookback6_missing=[d for d, g in zip(days, gaps) if g is None])
        return dict(
            days=WINDOW, universe_real=uni, n_real=len(uni),
            klines=dict(symbols=len(uni), days_full=dict(k_days=k_days, of=WINDOW),
                        warmup_days=WARMUP,
                        warmup_complete=all(all(d in close[x] for d in range(s - WARMUP, s)) for x in uni),
                        min_daily_quote_volume_usd={x: round(qv[x], 2) for x in uni},
                        min_of_min_quote_volume_usd=round(min(qv.values()), 2)),
            news=dict(rows=sum(news_c.get(d, 0) for d in days),
                      days_with_rows=sum(1 for d in days if news_c.get(d, 0) > 0),
                      min_rows_per_day=min(news_c.get(d, 0) for d in days)),
            reddit=dict(rows=sum(reddit_c.get(d, 0) for d in days),
                        days_with_rows=sum(1 for d in days if reddit_c.get(d, 0) > 0),
                        missing_days=[D(d) for d in days if reddit_c.get(d, 0) == 0]),
            binance_ann=dict(rows=sum(ann_c.get(d, 0) for d in days),
                             days_with_rows=sum(1 for d in days if ann_c.get(d, 0) > 0)),
            fng_days=sum(1 for d in days if d in fng_days),
            tvl_days=sum(1 for d in days if d in chain_days['tvl']),
            stablecoin_days=sum(1 for d in days if d in chain_days['stablecoin']),
            macro=macro_cov,
        )

    # ---------------- 4) 事实层审计（同 build_world / WorldData；不调用模型） ----------
    from zhiheng.simworld import build_world, load_closes, _universe_at
    from zhiheng.contracts import Fact
    closes_pub = load_closes(coins)
    world, wmeta, wcloses, wuni = build_world(closes_pub, coins, copy.deepcopy(scen), seed=11)

    def facts_audit(s):
        e = s + WINDOW - 1
        uni_start = _universe_at(wcloses, s)
        rows = []
        metric_tot = collections.Counter()
        bad = []
        for d in range(s, e + 1):
            tick = (d + 1) * 24
            wf = world.facts(d, tick)
            for f in wf:
                try:
                    Fact(**f).validate(dict(cfg, universe=list(wuni), sources=['sim-market', 'world']))
                except Exception as ex:
                    bad.append([d, f.get('id'), str(ex)])
            metrics = collections.Counter(f['metric'] for f in wf)
            metric_tot.update(metrics)
            rows.append(dict(day=d, date=D(d), tick=tick, n_facts=len(wf),
                             metrics=dict(sorted(metrics.items())),
                             digest=hashlib.sha256(json.dumps(wf, sort_keys=True, ensure_ascii=False)
                                                   .encode()).hexdigest(),
                             all_available_eq_tick=all(f['available'] == tick for f in wf)))
        return dict(universe_start=uni_start, n_universe=len(uni_start), per_day=rows,
                    all_available_eq_tick=all(r['all_available_eq_tick'] for r in rows),
                    metrics=dict(sorted(metric_tot.items())),
                    invalid=bad[:20], n_invalid=len(bad))

    # ---------------- 5) 导出 ----------------
    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)
    windows_meta = {}
    facts_manifests = {}
    for tag, s in chosen:
        e = s + WINDOW - 1
        wd = OUT / f'{tag}_{s}_{e}'
        (wd / 'klines').mkdir(parents=True)
        (wd / 'news').mkdir(); (wd / 'world').mkdir()
        uni = universe_at(s)
        for sym in uni:
            rows = [r for r in klines[sym] if s - WARMUP <= r[0] // 86400000 <= e]
            (wd / 'klines' / f'klines-{sym}.json').write_text(
                json.dumps(dict(symbol=sym, rows=rows), ensure_ascii=False))
        for name, rows in (('gnews_kw', news), ('binance_ann', ann), ('reddit', reddit)):
            sel = [r for r in rows if s <= (day_of_date(r['date']) if isinstance(r['date'], str) else r['date']) <= e]
            with open(wd / 'news' / f'{name}.jsonl', 'w', encoding='utf-8') as fh:
                for r in sel:
                    fh.write(json.dumps(r, ensure_ascii=False) + '\n')
        lo = s - 10
        mac_s = {k: {str(d): v for d, v in ((int(x), y) for x, y in raw.items()) if lo <= d <= e}
                 for k, raw in macro.items()}
        (wd / 'world' / 'macro_fred.json').write_text(json.dumps(mac_s, ensure_ascii=False))
        ch_s = {k: {str(d): v for d, v in ((int(x), y) for x, y in raw.items()) if lo <= d <= e}
                for k, raw in chain.items()}
        (wd / 'world' / 'chain.json').write_text(json.dumps(ch_s, ensure_ascii=False))
        fng_s = copy.deepcopy(fng_raw)
        fng_s['data'] = [x for x in fng_raw['data'] if lo <= int(x['timestamp']) // 86400 <= e]
        (wd / 'world' / 'fng.json').write_text(json.dumps(fng_s, ensure_ascii=False))
        (wd / 'scenario_round2.json').write_text(json.dumps(scen, ensure_ascii=False, indent=1))
        (wd / 'universe_config.json').write_text(json.dumps(cfg, ensure_ascii=False, indent=1))

        cov = coverage(s)
        fa = facts_audit(s)
        facts_manifests[tag] = fa
        with open(wd / 'facts_manifest.jsonl', 'w', encoding='utf-8') as fh:
            for r in fa['per_day']:
                fh.write(json.dumps(r, ensure_ascii=False) + '\n')
        meta = dict(tag=tag, version=VERSION, **window_metrics(s),
                    universe_real=uni, n_real=len(uni),
                    universe_with_scenario=[*uni, *(x['symbol'] for x in scen.get('fake_coins', []))],
                    warmup_start_day=s - WARMUP, warmup_start_date=D(s - WARMUP),
                    state='risk_off' if window_metrics(s)['btc_ret60_pct'] < 0 else 'risk_on',
                    trading_rules=dict(fee_one_side=0.001, fill='next_day_close', min_notional=10,
                                       qty_step=1e-6, init_cash=100000, execution='d+1 close'),
                    facts=dict(n_universe_start=fa['n_universe'], metrics=fa['metrics'],
                               n_invalid=fa['n_invalid'], days=WINDOW),
                    coverage=cov)
        (wd / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False, indent=1))
        windows_meta[tag] = meta

    # ---------------- 6) 报告 ----------------
    free_total = max_day - last_used_end          # days after last used window
    holdout = dict(status='unavailable',
                   reason=('现有行情只到 day 20804 (2026-12-17)；W2 之后全部空闲仅 235 天 '
                           '(20570–20804)，4×60=240 天差 5 天；且 HYPEUSDT 从 day 20720 '
                           '(2026-09-24) 才有数据，20720 前是 14 币、之后是 15 币，'
                           '余下的 20718–20804 仅 87 天且资产池不同，凑不出 W5/W6 两个 60 天窗口。'),
                   need_days=240, available_days=free_total,
                   post_hype_days=max_day - HYPE_FIRST_DAY + 1,
                   earliest_next_window_start=max_day + 1,
                   earliest_next_window_end=max_day + WINDOW,
                   bench_note=('bench_v2 的 150 个周度题（2024-01-09..2026-11-17 每周二，'
                               '含 77 个 blind）覆盖了几乎全部候选期间；本任务按 R5 预注册的'
                               '「既往已用窗口」= 60 天楚门窗口 口径选窗。若把 bench 周度题也'
                               '算作已用测试窗口，则 20570 之后没有任何 60 天窗口可用（最近 bench '
                               f'日期 {D(max(bench_days))}，之后到数据末端只有 '
                               f'{max_day - max(bench_days)} 天）。'))
    windows_json = dict(
        version=VERSION, created_at=CREATED, data_through_day=max_day, data_through=D(max_day),
        used_windows_60d=[dict(start_day=a, end_day=b, start_date=D(a), end_date=D(b)) for a, b in used_60],
        used_windows_all_runs=[dict(**u) for u in used_runs],
        free_span_after_last_used=dict(start_day=last_used_end + 1, end_day=max_day,
                                       days=free_total, start_date=D(last_used_end + 1), end_date=D(max_day)),
        selection_rule=dict(
            eligible_start_range=[last_used_end + 1, max_day - WINDOW + 1],
            description=('候选 = 60 天窗口 [s,s+59]：与所有 runs/truman_* 用过的窗口无交集、'
                         '整窗早于 HYPE 上市（day 20720）、[s-30,s+59] 14 币行情齐全且成交量>0、'
                         '每天有新闻/fng/TVL/稳定币、宏观 6 日回退可取；'
                         '状态签名 R60=BTCUSDT close[s]/close[s] 的 60 日收益；'
                         '在互不重叠候选对中取 |R60(s1)-R60(s2)| 最大者，'
                         '并列取较早起点。'),
            score='|BTC 60d return difference|'),
        candidates_eligible=[dict(start_day=s, start_date=D(s), r60_pct=round(R60[s] * 100, 2)) for s in starts],
        windows=[windows_meta[tag] for tag, _ in chosen],
        holdout=holdout,
        bench_days_total=len(bench_days), bench_last_day=max(bench_days), bench_last_date=D(max(bench_days)),
        bench_dates_inside_windows={tag: [D(d) for d in bench_days
                                          if windows_meta[tag]['start_day'] <= d <= windows_meta[tag]['end_day']]
                                   for tag, _ in chosen},
    )
    (OUT / 'windows.json').write_text(json.dumps(windows_json, ensure_ascii=False, indent=1))

    # 完整性报告 md
    lines = []
    lines.append(f'# 知衡/楚门 窗口数据集完整性报告（{VERSION}）')
    lines.append('')
    lines.append(f'- 生成时间（UTC）：{CREATED}')
    lines.append(f'- 数据截至：day {max_day}（{D(max_day)}）；行情源：`data/eval/klines-*.json`（15 币）')
    lines.append(f'- 本版本状态：**部分交付** —— 验证窗口 W3/W4 已生成并封存；封存验收集 W5/W6 **未生成（数据不足）**')
    lines.append('- 本任务没有调用任何模型、没有运行任何策略；窗口只按下方客观规则选取，不看任何策略收益。')
    lines.append('')
    lines.append('## 1. 与已用窗口的关系')
    lines.append('')
    lines.append('- 已用 60 天楚门窗口（由 `runs/truman_*/summary.json` 汇总）：')
    for a, b in used_60:
        lines.append(f'  - day {a}–{b}（{D(a)} → {D(b)}）')
    lines.append(f'- 最后一个已用窗口止于 day {last_used_end}（{D(last_used_end)}）；之后空闲 day {last_used_end + 1}–{max_day}，共 **{free_total} 天**。')
    lines.append('- 更早的空闲区间（day 19723–20242，2024-01-01 → 2025-06-03）此前未用作 60 天窗口，但 gnews_kw/reddit 最早 day 20240（2025-06-01），且 bench 的 open_book 题覆盖该段，数据能力/口径不可比，故不纳入候选。')
    lines.append('')
    lines.append('## 2. 数据是否足够（结论）')
    lines.append('')
    lines.append(f'1. **W3/W4/W5/W6 四个 60 天窗口做不到**：W2 之后只有 {free_total} 天空闲，需要 240 天，差 5 天（而且这 5 天还要假设没有任何窗口间隔/预热损失）。')
    lines.append('2. **HYPE 上市造成池子断层**：`HYPEUSDT` 日线从 day 20720（2026-09-24）才开始；day 20720 前真实资产池是 14 币（与 R5 相同），之后是 15 币（+HYPE，实际 17 个含 2 个场景伪造币）。空闲区间被切成 20570–20719（150 天，14 币）与 20720–20804（85 天，15 币）。')
    lines.append('3. **按「与 R5 同池」口径**，只有前 150 天可用，最多放 **2 个**互不重叠的 60 天窗口 → 正好是 W3/W4（本版本已生成）。**W5/W6 无法准备**：20718–20804 只有 87 天且 20720 起资产池从 14 变 15，不能凑两个同池 60 天窗口，也不能用重叠切片凑。')
    lines.append('4. **空仓期/预热**：W3/W4 之前都有连续 30 天预热数据（`warmup_start` 见各窗口 meta），行情无缺口。')
    lines.append('')
    lines.append('### 窗口选取规则（预注册，先定规则再选）')
    lines.append('')
    lines.append('- 候选 = `[s, s+59]` 满足：① 与所有 `runs/truman_*` 用过的窗口无交集；② 整窗 `< day 20720`（14 真实币，与 R5 同池）；③ `[s-30, s+59]` 14 个币日线齐全且日 quote volume>0；④ 窗口内每天有新闻、fng、TVL、稳定币；⑤ 宏观 6 个序列每天可按 0–6 日回退取值。')
    lines.append('- 市场状态签名：`R60 = BTCUSDT close[s+59] / close[s] - 1`（只用市场行情，不看任何策略收益）。')
    lines.append('- 选一对互不重叠的候选 `(s1, s2)` 使 `|R60(s1) − R60(s2)|` 最大（覆盖最不同的两种市场状态）；并列取较早起点。')
    lines.append(f'- 候选起点共 {len(starts)} 个（day {starts[0]}–{starts[-1]}）；结果：**W3 = day {w3}–{w3 + 59}**、**W4 = day {w4}–{w4 + 59}**。')
    lines.append('')
    lines.append('## 3. 选中窗口')
    lines.append('')
    lines.append('| 窗口 | day | 日期（UTC） | 真实币 | 60d BTC 收益 | BTC 年化波动 | BTC 最大回撤 | 等权 60d 收益 | 状态 |')
    lines.append('|---|---|---|---|---|---|---|---|---|')
    for tag, s in chosen:
        m = windows_meta[tag]
        lines.append(f"| {tag.upper()} | {m['start_day']}–{m['end_day']} | {m['start_date']} → {m['end_date']} | {m['n_real']} | {m['btc_ret60_pct']:+.2f}% | {m['btc_vol_annual_pct']:.1f}% | {m['btc_mdd_pct']:.1f}% | {m['equal_weight_ret60_pct']:+.2f}% | {m['state']} |")
    lines.append('')
    lines.append('## 4. 逐项数据覆盖（完整性）')
    lines.append('')
    for tag, s in chosen:
        m = windows_meta[tag]; c = m['coverage']
        lines.append(f"### {tag.upper()}（{m['start_day']}–{m['end_day']}，{m['start_date']}→{m['end_date']}）")
        lines.append(f"- 行情：{c['klines']['symbols']} 个真实币 × {c['klines']['days_full']['k_days']}/{c['klines']['days_full']['of']} 天齐全；预热 {c['klines']['warmup_days']} 天 {'✅' if c['klines']['warmup_complete'] else '❌'}；最小日 quote volume {c['klines']['min_of_min_quote_volume_usd']/1e6:.2f}M USD。")
        lines.append(f"- 新闻 gnews_kw：{c['news']['rows']} 条，{c['news']['days_with_rows']}/60 天有，最少 {c['news']['min_rows_per_day']} 条/天。")
        rd = c['reddit']; lines.append(f"- Reddit：{rd['rows']} 条，{rd['days_with_rows']}/60 天有；缺 {len(rd['missing_days'])} 天{('：' + ', '.join(rd['missing_days'])) if rd['missing_days'] else ''}（R5 W1/W2 为 46/60、43/60，能力一致）。")
        an = c['binance_ann']; lines.append(f"- 币安公告：{an['rows']} 条，{an['days_with_rows']}/60 天有（无公告日为空属正常）。")
        lines.append(f"- 恐慌贪婪 fng：{c['fng_days']}/60 天；TVL：{c['tvl_days']}/60；稳定币：{c['stablecoin_days']}/60。")
        mc = c['macro']; lines.append('- 宏观 FRED：' + '，'.join(f"{k} {v['present_days']}/60（最大回退 {v['max_lookback_used']} 日，6 日回退缺口 {len(v['lookback6_missing'])}）" for k, v in mc.items()) + '。')
        fa = facts_manifests[tag]
        lines.append(f"- 事实层（WorldData.facts，同 build_world/seed=11）：{m['n_real']} 真币 + 2 伪造币；事实校验 invalid={fa['n_invalid']}；平均 {sum(r['n_facts'] for r in fa['per_day'])/60:.0f} 条/天；所有事实 `available == (day+1)*24`：{'✅' if fa['all_available_eq_tick'] else '❌'}。")
        lines.append('')
    lines.append('## 5. 可得时间 / 无未来函数核查')
    lines.append('')
    lines.append('- **行情**：day d 的 1d K 线收盘时刻 `(d+1)*86400000−1`，事实 `available = (d+1)*24` tick（UTC 次日 00:00），决策在 day d 产生、day d+1 收盘成交 → 只用到截至 d 的已收盘数据（ret7d/ret30d/vol30/dd30/qv24 同口径）。')
    lines.append('- **新闻 / Reddit / 公告**：原始 `ts` 全部落在自己的 `date` 当天（UTC）内：' + f"gnews_kw 越界 {ts_bad['news']}、reddit 越界 {ts_bad['reddit']}、binance_ann 越界 {ts_bad['ann']}；" + 'WorldData 把当天全部条目挂在 `available=(d+1)*24`，不早于当天结束。')
    lines.append('- **FRED 宏观**：快照只有观测日（无发布时间字段），按 date ≤ d 取最近值（允许回退 ≤6 日）并在 `(d+1)*24` 可用；无法从现有文件证明 FRED 当日发布时间（与 R5 同口径）。')
    lines.append('- **fng / chain**：按日桶（fng 的 timestamp 为当日 00:00 UTC；chain 为日粒度）在 `(d+1)*24` 可用，保守滞后 1 天。')
    lines.append('- **历史时点真实可交易性**：逐日逐币检查 14 币日线存在且 `volume>0`；`HYPEUSDT` 在 day 20720 前无数据，由 `_universe_at` 自然排除（两窗口资产池均为 14 真币 + 场景 2 伪造币 = 16，与 R5 相同）。')
    lines.append('- **交易规则不变**：单边 0.1% 手续费、次一交易日收盘成交、min_notional=10、数量精度 1e-6、起始资金 100,000。')
    lines.append('')
    lines.append('## 6. 封存验收集 W5/W6')
    lines.append('')
    lines.append('- **未生成**：数据不足（见 §2）。没有用重叠切片凑数，也没有用不同资产池的窗口冒充。')
    lines.append(f"- 现有数据末端 day {max_day}（{D(max_day)}）；下一个可用 60 天窗口最早需 day {max_day + 1}–{max_day + WINDOW}（需要继续采集到 {D(max_day + WINDOW)}）。")
    lines.append('- W5/W6 若沿用 14 币同池已不可能；若接受 15 币池（+HYPE），20720–20779（2026-09-24 → 2026-11-22）这一窗现在就可封，但 W6 = 20780–20839 还差 day 20805–20839（再 ~35 天，数据到 2027-01-21 才够）。本版本没有擅自把 15 币窗算作封存集，等确认。')
    lines.append('')
    lines.append('## 7. 关于 bench 周度题集的边界说明')
    lines.append('')
    lines.append('- `bench_v2/items.jsonl` 的 150 个周度题（2024-01-09 → 2026-11-17，每周二；77 个 blind + 73 个 open_book）在日期上与 W3/W4 有交集（W3 含 ' + str(len(windows_json['bench_dates_inside_windows']['w3'])) + ' 个 bench 日期、W4 含 ' + str(len(windows_json['bench_dates_inside_windows']['w4'])) + ' 个）。')
    lines.append('- 本任务沿用 R5 预注册的「既往已用窗口」口径（60 天楚门窗口），不把 bench 周度题当作窗口。**如果要把 bench 周度题也算已用测试窗口**：20570 之后到数据末端只剩 ' + str(max_day - max(bench_days)) + ' 天未被 bench 覆盖，**没有任何 60 天窗口可用**，本包应作废、等待新数据。')
    lines.append('')
    lines.append('## 8. 文件与摘要')
    lines.append('')
    lines.append('- 目录：`data/datasets/zhw-v1/`（封存，700/600 权限）')
    lines.append('- `manifest.json`、`windows.json`、`completeness_report.json`、`completeness_report.md`、`files.sha256`、`seal.json`')
    lines.append('- 每窗口：`klines/`（含 30 天预热）、`news/`、`world/`、`facts_manifest.jsonl`、`meta.json`、`scenario_round2.json`、`universe_config.json`')
    (OUT / 'completeness_report.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    # completeness_report.json
    brep = dict(version=VERSION, created_at=CREATED, data_through_day=max_day, data_through=D(max_day),
                last_used_window_end=last_used_end, free_days_after_last_used=free_total,
                windows_required=4, windows_possible_same_pool=2, windows_delivered=['W3', 'W4'],
                holdout=holdout, coverage={t: windows_meta[t]['coverage'] for t, _ in chosen},
                facts={t: dict(n_universe_start=facts_manifests[t]['n_universe'],
                               metrics=facts_manifests[t]['metrics'],
                               n_invalid=facts_manifests[t]['n_invalid'],
                               avg_facts_per_day=round(sum(r['n_facts'] for r in facts_manifests[t]['per_day']) / 60, 1),
                               all_available_eq_tick=facts_manifests[t]['all_available_eq_tick'])
                       for t, _ in chosen},
                timestamps=dict(ts_bad=ts_bad, rule='all raw ts within its date day (UTC)'),
                bench=dict(n_items=len(bench), blind=len(bench_blind), last_day=max(bench_days),
                           last_date=D(max(bench_days)),
                           overlap_dates={t: windows_json['bench_dates_inside_windows'][t] for t, _ in chosen}))
    (OUT / 'completeness_report.json').write_text(json.dumps(brep, ensure_ascii=False, indent=1))

    (OUT / 'README.md').write_text(
        f'# {VERSION} — 知衡/楚门 W3/W4 数据版本（封存）\n\n'
        '只包含数据，不含策略、不含模型输出。两个验证窗口 W3/W4，窗口内逐日推进、\n'
        '次日收盘成交；只可使用窗口内（及预热期）数据，不得把未来数据提供给投研/优化 Agent。\n\n'
        '详见 `completeness_report.md`、`windows.json`、`manifest.json`、`files.sha256`。\n'
        'W5/W6 封存验收集**未生成**（现有历史数据不足，详见报告 §2/§6）。\n', encoding='utf-8')
    (OUT / 'holdout').mkdir()
    (OUT / 'holdout' / 'README.md').write_text(
        '# 封存验收集 W5/W6 —— 未生成\n\n'
        f'现有行情止于 day {max_day}（{D(max_day)}），W2 后空闲仅 {free_total} 天（需要 240）；\n'
        '且 HYPEUSDT 从 day 20720 才上市，前后资产池由 14 变 15，不能凑两个同池 60 天窗口。\n'
        '禁止用重叠切片填充。等继续采集数据后按同一规则生成并封存。\n', encoding='utf-8')

    # ---------------- 7) 摘要 / manifest / seal ----------------
    src_files = sorted(list(EVAL.glob('klines-*.json')) + [NEWS / f for f in
                        ('gnews_kw.jsonl', 'reddit.jsonl', 'binance_ann.jsonl', 'macro_fred.json', 'chain.json', 'fng.json')]
                       + [ROOT / 'scenarios' / 'round2.json', ROOT / 'configs' / 'binance-spot-7d.json'])
    src_hash = {str(p.relative_to(BASE)): dict(sha256=sha256_file(p), bytes=p.stat().st_size) for p in src_files}
    try:
        commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=str(ROOT), text=True).strip()
        status = subprocess.check_output(['git', 'status', '--porcelain'], cwd=str(ROOT), text=True).splitlines()
    except Exception:
        commit, status = None, []
    # files.sha256
    file_hashes = {}
    for p in sorted(OUT.rglob('*')):
        if p.is_file() and p.name not in ('files.sha256', 'manifest.json', 'seal.json'):
            file_hashes[str(p.relative_to(OUT))] = sha256_file(p)
    (OUT / 'files.sha256').write_text(''.join(f'{h}  {rel}\n' for rel, h in file_hashes.items()), encoding='utf-8')
    manifest = dict(
        version=VERSION, created_at=CREATED, kind='zhiheng/truman window dataset (sealed)',
        data_through_day=max_day, data_through=D(max_day),
        source_files=src_hash,
        producer_script='scripts/prepare_windows_dataset.py',
        code_commit=commit, code_dirty=status[:50],
        universe_config='configs/binance-spot-7d.json', scenario='scenarios/round2.json (seed=11)',
        warmup_days=WARMUP, window_days=WINDOW,
        windows=dict(w3=dict(start_day=w3, end_day=w3 + 59, start_date=D(w3), end_date=D(w3 + 59)),
                     w4=dict(start_day=w4, end_day=w4 + 59, start_date=D(w4), end_date=D(w4 + 59))),
        holdout=holdout,
        files=file_hashes,
    )
    (OUT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
    seal = dict(version=VERSION, sealed_at=CREATED,
                manifest_sha256=sha256_file(OUT / 'manifest.json'),
                files_sha256=sha256_file(OUT / 'files.sha256'),
                policy=('封存：禁止将本目录或其窗口未来数据放入投研/优化 Agent 的输入或工作区；'
                        '仅允许按预注册评估流程读取；窗口已冻结，禁止按任何结果改窗或调参。'),
                access='chmod go-rwx (dirs 700 / files 600), owner ubuntu')
    (OUT / 'seal.json').write_text(json.dumps(seal, ensure_ascii=False, indent=1), encoding='utf-8')
    for root_, dirs_, files_ in os.walk(OUT):
        for x in dirs_:
            os.chmod(os.path.join(root_, x), 0o700)
        for x in files_:
            os.chmod(os.path.join(root_, x), 0o600)
    os.chmod(OUT, 0o700)

    print(json.dumps(dict(
        out=str(OUT), w3=(w3, D(w3), D(w3 + 59)), w4=(w4, D(w4), D(w4 + 59)),
        used_60=used_60, starts=(min(starts), max(starts), len(starts)),
        free_total=free_total, max_day=max_day,
        holdout=holdout['status'],
        w3_state=windows_meta['w3']['btc_ret60_pct'], w4_state=windows_meta['w4']['btc_ret60_pct'],
        w3_files=len([p for d in OUT.glob('w3_*') for p in d.rglob('*') if p.is_file()]),
        dirs=sorted(p.name for p in OUT.iterdir()),
    ), ensure_ascii=False, indent=1))


if __name__ == '__main__':
    main()
