"""各语言的时限倍数（§12.21）：题目时限按 C / C++ 定，其余语言乘上倍数。

题目列 ``time_factors`` 只存与默认不同的，全是默认就存 NULL。倍数在派任务时乘进时限，
评测机收到的就是实际时限，不必认识倍数。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Mapping, Optional, Tuple

from ..judging.languages import OPTIONAL_LANGUAGES, optional_language_of

#: C / C++ 固定 1 倍
DEFAULT_TIME_FACTORS: Dict[str, float] = {"python": 2.0, "java": 2.0, "kotlin": 2.0}
MIN_FACTOR, MAX_FACTOR = 1.0, 10.0


def clean(value: Any) -> Tuple[Dict[str, float], bool]:
    """认得出的语言 → 倍数（夹到 1–10）；第二项是有没有改动过或丢掉过什么。"""
    if not isinstance(value, Mapping):
        return {}, value is not None
    factors, changed = {}, False
    for name, raw in value.items():
        # NaN 与无穷大在 JSON 里写得出来（Python 的解析器认），比较时会漏过去
        if name not in OPTIONAL_LANGUAGES or isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                or raw != raw:
            changed = True
            continue
        factors[name] = float(min(max(raw, MIN_FACTOR), MAX_FACTOR))
        changed = changed or factors[name] != raw
    return factors, changed


def dump(value: Optional[Mapping[str, float]]) -> Optional[str]:
    """存进库的写法：只留与默认不同的，没有就是 None。"""
    kept = {name: factor for name, factor in clean(value)[0].items() if factor != DEFAULT_TIME_FACTORS[name]}
    return json.dumps(kept, sort_keys=True) if kept else None


def custom(raw: Optional[str]) -> Dict[str, float]:
    """题目上单独设过的倍数。"""
    try:
        return clean(json.loads(raw))[0] if raw else {}
    except ValueError:
        return {}


def load(raw: Optional[str]) -> Dict[str, float]:
    """这道题每种语言实际用的倍数。"""
    return {**DEFAULT_TIME_FACTORS, **custom(raw)}


def limit_for(time_limit_ms: int, raw: Optional[str], source_name: Optional[str]) -> int:
    """评 ``source_name`` 这份代码时的时限。"""
    language = optional_language_of(source_name or "")
    return int(round(time_limit_ms * load(raw)[language])) if language else time_limit_ms
