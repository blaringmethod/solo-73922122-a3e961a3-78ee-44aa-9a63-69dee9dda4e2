"""响应渲染：同一条内部计数表示按请求的格式输出。

- 默认（未指定 `format=counts`）：沿用旧格式，染料以逐份名称列表返回；
- 计数格式：染料以"名称 -> 份数"映射返回，绝不逐份展开。
"""

from __future__ import annotations

from typing import Any, Dict, List, Union

from .planner import Counts, counts_to_map, counts_to_names, normalize_counts

DyeAny = Union[Dict[str, int], List[str], Counts]


def format_counts(value: Counts) -> Dict[str, int]:
    """计数格式：名称 -> 份数映射（空组返回空对象）。"""
    return counts_to_map(value)


def format_names(value: Counts) -> List[str]:
    """旧默认格式：逐份名称列表。"""
    return counts_to_names(value)


def render_group(value: Counts, counts_response: bool) -> Any:
    return format_counts(value) if counts_response else format_names(value)


def render_any(value: DyeAny, counts_response: bool) -> Any:
    """接受旧库里的名称数组或新库里的计数对象，按目标格式渲染。"""
    return render_group(normalize_counts(value), counts_response)


__all__ = ["format_counts", "format_names", "render_group", "render_any"]
