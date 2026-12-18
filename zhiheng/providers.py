"""Optional model boundary. No tools, model keys or implicit chat history in the kernel."""
from .contracts import Decision, encode

from pathlib import Path as _Path
import os as _os

PROMPT_DIR = _Path(__file__).resolve().parent / 'prompts'


def load_prompt(name=None):
    """读 zhiheng/prompts/<name>.txt；默认 expert_v1（可用 ZHIHENG_PROMPT 覆盖）。"""
    name = name or _os.environ.get('ZHIHENG_PROMPT') or 'expert_v1'
    p = PROMPT_DIR / (name if name.endswith('.txt') else name + '.txt')
    return p.read_text(encoding='utf-8').strip()


PLANNER_INSTRUCTIONS = load_prompt()


class PydanticPlanner:
    def __init__(self, model=None, *, agent=None):
        if agent is None:
            from pydantic_ai import Agent  # optional dependency, not used by offline engine
            agent = Agent(model, output_type=Decision, instructions=PLANNER_INSTRUCTIONS)
        self.agent = agent

    async def __call__(self, context):
        from dataclasses import replace
        out = (await self.agent.run(encode(context))).output
        live = {f['id'] for f in context.get('evidence', [])}
        ev = [x for x in (out.evidence or []) if x in live]
        uni = set((context.get('mandate') or {}).get('universe') or [])
        tg = [t for t in (out.target or []) if t.symbol in uni]
        if ev != list(out.evidence or []) or len(tg) != len(out.target or []):
            out = replace(out, evidence=ev, target=tg)
        return out
