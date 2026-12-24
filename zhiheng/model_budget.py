"""Decision-context budget derived from the configured model, never a constant.

The packet handed to the planner is capped in bytes (kernel `packet(s, budget)`).
That cap is computed from the model's own context window: read the model's
context/output limits from the model catalog (fresh local cache, else the bundled
snapshot in configs/model-catalog.json) and take a fraction of the usable window.
Refresh the catalog with: python -m zhiheng.model_budget --refresh
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
import uuid

CATALOG_URL = 'https://opencode.ai/zen/go/v1/models'
SNAPSHOT = Path(__file__).resolve().parent.parent / 'configs' / 'model-catalog.json'
CACHE = Path(os.environ.get('ZHIHENG_MODEL_CATALOG', os.path.expanduser('~/.cache/zhiheng/model-catalog.json')))
DEFAULT_MODEL = 'deepseek-v4.1-flash'
DEFAULT_FRACTION = 0.25
DEFAULT_RESERVE_TOKENS = 8192
# Conservative upper bound on token count: UTF-8 JSON with CJK chars is ~3 bytes/char
# and ~1 token/char, so assuming 1 token per 1.5 bytes overestimates tokens (safe side).
BYTES_PER_TOKEN = 1.5


def fetch_catalog(timeout=15):
    import urllib.request
    req = urllib.request.Request(CATALOG_URL, headers={'User-Agent': 'zhiheng-research/0.3'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = json.load(resp)
    models = raw.get('data', raw) if isinstance(raw, dict) else raw
    out = []
    for m in models:
        if not isinstance(m, dict) or not m.get('id'):
            continue
        limit = m.get('limit') or {}
        out.append({'id': m['id'], 'context_tokens': int(limit.get('context') or 0),
                    'output_tokens': int(limit.get('output') or 0)})
    return out


def refresh_cache(timeout=15):
    models = fetch_catalog(timeout=timeout)
    payload = {'source': CATALOG_URL, 'fetched_at': int(time.time()), 'models': models}
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    tmp = CACHE.with_name(f'{CACHE.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(tmp, CACHE)
    return payload


def _read_models(path: Path):
    if not path.exists():
        return None
    try:
        obj = json.loads(path.read_text(encoding='utf-8'))
        if obj.get('models'):
            return obj['models']
    except (OSError, ValueError):
        return None
    return None


def catalog():
    """Fresh cache first, then the bundled snapshot. Never hits the network."""
    for path in (CACHE, SNAPSHOT):
        models = _read_models(path)
        if models:
            return models
    raise RuntimeError('model catalog unavailable; run python -m zhiheng.model_budget --refresh')


def model_entry(model):
    # 若本地缓存未命中（旧缓存落后于仓内新模型），回退检查仓内 SNAPSHOT
    found_any = False
    for path in (CACHE, SNAPSHOT):
        models = _read_models(path)
        if not models:
            continue
        found_any = True
        for m in models:
            if m['id'] == model:
                return m
    if not found_any:
        raise RuntimeError('model catalog unavailable; run python -m zhiheng.model_budget --refresh')
    raise ValueError(f'model {model!r} not in catalog; run python -m zhiheng.model_budget --refresh')


def context_budget(model=DEFAULT_MODEL, *, fraction=DEFAULT_FRACTION,
                   reserve_tokens=DEFAULT_RESERVE_TOKENS):
    """Derive the packet byte budget from the model's context window."""
    entry = model_entry(model)
    ctx = int(entry.get('context_tokens') or 0)
    out = int(entry.get('output_tokens') or 0)
    if ctx <= 0:
        raise ValueError(f'model {model!r} has no context window in the catalog')
    if not 0 < float(fraction) <= 0.9:
        raise ValueError('context_fraction must be in (0, 0.9]')
    reserve = min(reserve_tokens, ctx // 2)
    budget_tokens = int((ctx - reserve) * float(fraction))
    if budget_tokens <= 0:
        raise ValueError(f'model {model!r} context window too small for a decision packet')
    return dict(model=model, context_tokens=ctx, output_tokens=out, fraction=float(fraction),
                reserve_tokens=reserve, budget_tokens=budget_tokens,
                bytes_per_token=BYTES_PER_TOKEN, budget_bytes=int(budget_tokens * BYTES_PER_TOKEN),
                catalog_source=CATALOG_URL)


def budget_from_config(cfg):
    model = cfg.get('model')
    if not isinstance(model, str) or not model.strip():
        raise ValueError('config must name the model: the context budget is derived from its context window')
    return context_budget(model, fraction=float(cfg.get('context_fraction', DEFAULT_FRACTION)))


if __name__ == '__main__':
    import argparse
    p = argparse.ArgumentParser(description='Show or refresh the model-derived decision context budget')
    p.add_argument('--refresh', action='store_true')
    p.add_argument('--model', default=DEFAULT_MODEL)
    p.add_argument('--fraction', type=float, default=DEFAULT_FRACTION)
    a = p.parse_args()
    if a.refresh:
        obj = refresh_cache()
        print(json.dumps({'source': obj['source'], 'fetched_at': obj['fetched_at'],
                          'models': len(obj['models'])}, ensure_ascii=False))
    print(json.dumps(context_budget(a.model, fraction=a.fraction), ensure_ascii=False))
