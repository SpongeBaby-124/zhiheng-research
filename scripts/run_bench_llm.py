"""Run LLM models on the Zhiheng weekly selection benchmark.

Each (model, item) is one chat completion: the item's point-in-time prompt in, a small
JSON decision out. Results are appended to a JSONL file keyed by (model, item) so the run
is resumable; nothing about the future (labels.jsonl) is ever sent to a model.

Usage:
  python scripts/run_bench_llm.py --models deepseek-v4.1-flash,kimi-k3 --split blind
  python scripts/run_bench_llm.py --models ... --out bench/results.jsonl --concurrency 10
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import re
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from zhiheng.llm import BASE_URL, api_key, make_client  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / 'bench'
DEFAULT_MODELS = 'deepseek-v4.1-flash,deepseek-v4-pro,kimi-k3,glm-5.3,qwen3.8-max,grok-4.7,gpt-6-luna,claude-haiku-5-5,gemini-4-argon,minimax-m3'


def parse_decision(text):
    """Extract the first valid JSON object; return (pick, confidence, reason)."""
    if not text:
        return None, None, None
    obj = None
    fenced = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', text, re.S)
    if fenced:
        try:
            cand = json.loads(fenced.group(1))
            if isinstance(cand, dict):
                obj = cand
        except Exception:
            obj = None
    if obj is None:
        # 用 raw_decode 逐个尝试提取首个完整 JSON 对象，避免正文含多个 {...} 跨块截取失败
        dec = json.JSONDecoder()
        pos = 0
        while True:
            idx = text.find('{', pos)
            if idx < 0:
                break
            try:
                cand, _ = dec.raw_decode(text, idx)
                if isinstance(cand, dict):
                    obj = cand
                    break
            except Exception:
                pass
            pos = idx + 1
    if not isinstance(obj, dict):
        return None, None, None
    pick = obj.get('pick')
    conf = obj.get('confidence')
    reason = obj.get('reason')
    if isinstance(pick, str):
        pick = pick.strip().upper().replace(' ', '')
    if not isinstance(pick, str):
        pick = None
    if isinstance(conf, bool):
        conf = None
    else:
        try:
            c_int = int(conf)
            conf = c_int if 0 <= c_int <= 100 else None
        except Exception:
            conf = None
    if not isinstance(reason, str):
        reason = None
    return pick, conf, reason


PARAMS = {}


async def _get_params(model, params_lock=None):
    async def _init():
        if model not in PARAMS:
            PARAMS[model] = dict(max_tokens=2500, reasoning_effort='low', temperature=0)
            if model == 'minimax-m3':
                # reasoning 会把 2500 吃光、拿不到 JSON，单独给更大预算
                PARAMS[model]['max_tokens'] = 6000
        return dict(PARAMS[model])
    if params_lock is not None:
        async with params_lock:
            return await _init()
    return await _init()


async def call_model(client, model, item, timeout, retries, api_model=None, params_lock=None):
    last_err = None
    param_drops = 0
    attempt = 0
    while attempt < retries:
        t0 = time.monotonic()
        params = await _get_params(model, params_lock)
        try:
            resp = await asyncio.wait_for(
                client.chat.completions.create(
                    model=api_model or model,
                    messages=[{'role': 'user', 'content': item['prompt']}],
                    **params), timeout)
            msg = resp.choices[0].message
            content = msg.content or ''
            if resp.choices[0].finish_reason == 'length' and len(content) < 10:
                # reasoning ate the budget: retry once with more room
                if params_lock is not None:
                    async with params_lock:
                        PARAMS[model]['max_tokens'] = 6000
                else:
                    PARAMS[model]['max_tokens'] = 6000
                raise RuntimeError('finish_reason=length; retrying with larger max_tokens')
            usage = resp.usage
            pick, conf, reason = parse_decision(content)
            valid = pick in item['universe'] or pick == 'CASH'
            return dict(model=model, id=item['id'], split=item['split'], pick=pick if valid else None,
                        raw_pick=pick, valid=valid, confidence=conf, reason=reason,
                        content=content[:1500], latency_s=round(time.monotonic() - t0, 2),
                        usage=dict(prompt=getattr(usage, 'prompt_tokens', None),
                                   completion=getattr(usage, 'completion_tokens', None)),
                        error=None)
        except Exception as exc:
            msg = str(exc)
            last_err = f'{type(exc).__name__}: {msg[:300]}'
            # 仅删除错误信息中明确提到的且仍在 PARAMS 中的字段；若已被并发协程删掉则直接按最新参数重试，绝不误删 temperature=0
            mentioned = [k for k in ('reasoning_effort', 'temperature') if k in msg]
            if mentioned and len(params) > 1 and param_drops < 3:
                async def _drop():
                    changed = False
                    for k in mentioned:
                        if k in PARAMS[model]:
                            PARAMS[model].pop(k, None)
                            changed = True
                    # 若当前协程用了旧参数（该 key 在 params 里但已被其他协程从 PARAMS 删掉），直接重跑不误删其他字段
                    stale_param = any(k in params and k not in PARAMS[model] for k in mentioned)
                    return changed or stale_param
                if params_lock is not None:
                    async with params_lock:
                        should_retry = await _drop()
                else:
                    should_retry = await _drop()
                if should_retry:
                    param_drops += 1
                    continue
            attempt += 1
            if attempt < retries:
                await asyncio.sleep(min(20, 2 * (attempt ** 2)))
    return dict(model=model, id=item['id'], split=item['split'], pick=None, raw_pick=None, valid=False,
                confidence=None, reason=None, content=None, latency_s=None, usage=None, error=last_err)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--models', default=DEFAULT_MODELS)
    ap.add_argument('--split', choices=['all', 'blind', 'open_book'], default='all')
    ap.add_argument('--items', default=str(BENCH / 'items.jsonl'))
    ap.add_argument('--out', default=str(BENCH / 'results.jsonl'))
    ap.add_argument('--concurrency', type=int, default=10)
    ap.add_argument('--limit', type=int, default=0, help='only first N items (smoke test)')
    ap.add_argument('--retries', type=int, default=3)
    ap.add_argument('--timeout', type=float, default=180.0)
    ap.add_argument('--base-url', default=BASE_URL)
    a = ap.parse_args()

    items = [json.loads(l) for l in Path(a.items).read_text(encoding='utf-8').splitlines() if l.strip()]
    if a.split != 'all':
        items = [x for x in items if x['split'] == a.split]
    if a.limit:
        items = items[:a.limit]
    models, remote = [], {}
    for p in [x.strip() for x in a.models.split(',') if x.strip()]:
        lab, _, rid = p.partition('=')
        models.append(lab); remote[lab] = rid or lab

    out_path = Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out_path.exists():
        for line in out_path.read_text(encoding='utf-8').splitlines():
            try:
                r = json.loads(line)
                # 只要无 API 报错（含模型返回非法币种 valid=False），断点续跑即视为已作答不无限重跑
                if not r.get('error'):
                    done.add((r['model'], r['id']))
            except Exception:
                continue
    tasks = [(m, it) for m in models for it in items if (m, it['id']) not in done]
    print(f'items={len(items)} models={len(models)} todo={len(tasks)} already_done={len(done)}', flush=True)
    if not tasks:
        return
    key = api_key()
    hdr = {'User-Agent': 'zhiheng-bench/0.1'}
    if 'opencode' in a.base_url:
        hdr['x-opencode-session'] = str(uuid.uuid4())
    # 走 zhiheng.llm.make_client：自带跨进程并发上限和 429/5xx 退避，避免默认并发直接打爆限流
    clients = {m: make_client(a.base_url, key, dict(hdr)) for m in models}
    sem = asyncio.Semaphore(a.concurrency)
    lock = asyncio.Lock()
    params_lock = asyncio.Lock()   # 在当前事件循环内创建，避免跨事件循环绑定
    completed = 0
    failed = 0
    t0 = time.monotonic()

    async def run_one(model, item):
        async with sem:
            res = await call_model(clients[model], model, item, a.timeout, a.retries,
                                   api_model=remote.get(model, model), params_lock=params_lock)
        async with lock:
            with out_path.open('a', encoding='utf-8') as f:
                f.write(json.dumps(res, ensure_ascii=False) + '\n')
            nonlocal completed, failed
            completed += 1
            if res['error']:
                failed += 1
            if completed % 25 == 0 or completed == len(tasks):
                print(f'{completed}/{len(tasks)} elapsed={time.monotonic()-t0:.0f}s failed={failed}', flush=True)

    try:
        for chunk_start in range(0, len(tasks), 250):
            chunk = tasks[chunk_start:chunk_start + 250]
            await asyncio.gather(*[run_one(m, it) for m, it in chunk])
    finally:
        await asyncio.gather(*(c.close() for c in clients.values() if hasattr(c, 'close')), return_exceptions=True)
    print(f'DONE completed={completed} failed={failed} in {time.monotonic()-t0:.0f}s', flush=True)


if __name__ == '__main__':
    asyncio.run(main())
