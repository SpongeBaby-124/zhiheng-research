"""Wire types. Provider names, tools and credentials never come from model output."""
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import math
from typing import Literal, Protocol

Skill = Literal['disclosure', 'market', 'coverage']
SKILLS = frozenset(('disclosure', 'market', 'coverage'))


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


@dataclass(frozen=True)
class Ticket:
    key: str
    skill: Skill
    subject: str
    question: str
    acceptance: str
    requires: list[str] = field(default_factory=list)  # IDs of live facts; AND gate


@dataclass(frozen=True)
class Target:
    """One line of the target portfolio: weight is a fraction of equity (0..1)."""
    symbol: str
    weight: float


@dataclass(frozen=True)
class Decision:
    action: Literal['work', 'wait', 'publish']
    reason: str
    add: list[Ticket] = field(default_factory=list)
    cancel: list[str] = field(default_factory=list)
    review_at: int | None = None  # absolute business-clock tick
    target: list[Target] = field(default_factory=list)   # 计划结论：空列表 = 显式清仓（全现金），不会回退到排名第一
    why_better: str = ''          # why this target beats holding what we have
    evidence: list[str] = field(default_factory=list)    # fact ids supporting the trade-off
    rejudge_if: str = ''          # what would make the planner change its mind


@dataclass(frozen=True)
class Fact:
    id: str
    subject: str
    metric: str
    value: str
    source: str
    ref: str
    available: int
    expires: int | None = None
    replaces: str | None = None

    def validate(self, cfg):
        # 'MARKET' is the sentinel subject for market-wide facts (macro/fng/tvl/stablecoin)
        if (self.subject not in cfg['universe'] and self.subject != 'MARKET') or self.source not in cfg['sources']:
            raise ValueError('fact outside mandate')
        if self.subject == 'MARKET' and self.metric == cfg['metric']:
            raise ValueError('MARKET cannot hold ranking metric')
        for s in (self.id, self.metric, self.value, self.source, self.ref):
            if not isinstance(s, str) or not s.strip() or len(s) > 1024:
                raise ValueError('invalid fact field')
        if self.replaces is not None and (not isinstance(self.replaces, str) or not self.replaces.strip() or len(self.replaces) > 1024):
            raise ValueError('invalid replaces field')
        if type(self.available) is not int or (self.expires is not None and
                (type(self.expires) is not int or self.expires <= self.available)):
            raise ValueError('invalid evidence time interval')
        if self.metric == cfg['metric']:
            try:
                val = Decimal(self.value)
                if not val.is_finite() or not math.isfinite(float(val)):
                    raise ValueError('nonfinite metric')
            except (InvalidOperation, OverflowError) as exc:
                raise ValueError('invalid comparable metric') from exc


class Planner(Protocol):
    async def __call__(self, context: dict) -> Decision: ...
