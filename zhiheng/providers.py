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


try:
    PLANNER_INSTRUCTIONS = load_prompt()
except OSError:
    # 避免运行期传入非法 ZHIHENG_PROMPT 环境变量直接阻断整个包导入
    PLANNER_INSTRUCTIONS = (PROMPT_DIR / 'expert_v1.txt').read_text(encoding='utf-8').strip()


class PydanticPlanner:
    def __init__(self, model=None, *, agent=None):
        if agent is None:
            from pydantic_ai import Agent  # optional dependency, not used by offline engine
            agent = Agent(model, output_type=Decision, instructions=load_prompt())
        self.agent = agent

    async def __call__(self, context):
        # 不静默修补模型输出：非法 evidence / target 一律交给引擎 _check() 拒收并留痕
        return (await self.agent.run(encode(context))).output
