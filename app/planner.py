"""续洗求解器（纯函数，不依赖数据库与 Web 框架）。

状态空间
--------
- 槽内残留染料：按染料名到份数的映射表示（Counts，排序后的 (名称, 数量) 元组）
- 剩余换水额度：非负整数
- 尚未洗的布：piece id 集合

染料始终以"名称 -> 份数"保存，份数再大也不会展开成逐份的元素；求解器只关心
槽内**有哪些**染料（是否与布兼容），份数多少不影响兼容性与可解性，因此
状态键折叠为染料名集合，百万份与一份的规划代价相同。

动作
----
1. wash(p)  —— 洗布 p
   * 仅当槽内残留染料都是 p 可接触的染料；
   * p 出槽时会按其预填的某一组结果（逐种染料的份数）向槽内新增染料，
     具体是哪一组由现场回报决定，服务端无法预知。
2. change   —— 换水
   * 仅当槽内有残留且还有额度；清空残留并扣一次额度。

"当下能做"的判定（保证无论结果如何都能在额度内洗完）
----------------------------------------------------
对每个候选动作，枚举其所有可能分支：
- wash 的分支是 p 的每一组预填结果；
- change 的分支只有一个（空槽）。
所有分支到达的新状态都必须仍然可解。这是一个 AND-OR 规划：
动作由我们选择（OR），结果由环境选择（AND，需全部分支可解）。
状态空间有限且每条路径都单调推进（待洗布减少或额度减少），
因此带记忆化的递归一定终止。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple, Union

# 染料份数：按名称排序的 (名称, 正整数份数) 元组，例如 (("A", 3), ("B", 1))
Counts = Tuple[Tuple[str, int], ...]
# 兼容旧名：以前 Tank 是排序后的逐份名称元组，现在统一为计数表示
Tank = Counts
Action = dict

DyeInput = Union[Mapping[str, int], Iterable[str], Counts]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _add_count(totals: Dict[str, int], name: object, count: object) -> None:
    if not isinstance(name, str):
        raise ValueError("染料名必须是字符串")
    name = name.strip()
    if not name:
        raise ValueError("染料名不能为空")
    if not _is_int(count) or count < 0:  # type: ignore[operator]
        raise ValueError(f"染料 {name} 的数量必须是非负整数")
    if count:
        totals[name] = totals.get(name, 0) + count  # type: ignore[operator]


def normalize_counts(dyes: DyeInput) -> Counts:
    """把映射、名称可迭代对象或已有 Counts 规范化为计数元组。

    - {"A": 2, "B": 1} -> (("A", 2), ("B", 1))
    - ["B", "A", "A"]  -> (("A", 2), ("B", 1))
    - 负数或非整数抛 ValueError；0 份的条目被丢弃。
    整个过程只按"种"处理，不按份展开。
    """
    totals: Dict[str, int] = {}

    if isinstance(dyes, Mapping):
        for name, count in dyes.items():
            _add_count(totals, name, count)
    else:
        items = list(dyes)
        if items and all(
            isinstance(item, (tuple, list)) and len(item) == 2
            and isinstance(item[0], str) and _is_int(item[1])
            for item in items
        ):
            # 已经是 (名称, 数量) 形式
            for name, count in items:  # type: ignore[misc]
                _add_count(totals, name, count)
        else:
            # 旧格式：逐份的名称列表
            for name in items:
                if not isinstance(name, str):
                    raise ValueError("染料名必须是字符串")
                _add_count(totals, name, 1)

    return tuple(sorted((name, count) for name, count in totals.items() if count))


# 旧名保留给已有调用方
normalize_tank = normalize_counts


def counts_to_map(counts: Counts) -> Dict[str, int]:
    """计数表示 -> JSON 友好的映射（不展开）。"""
    return {name: count for name, count in counts}


def counts_to_names(counts: Counts) -> List[str]:
    """计数表示 -> 旧格式的逐份名称列表（仅用于旧默认响应，按需展开）。"""
    return [name for name, count in counts for _ in range(count)]


def add_groups(tank: Counts, group: Counts) -> Counts:
    """出槽新增染料按染料逐种累加到槽内（份数相加，不展开）。"""
    totals = dict(tank)
    for name, count in group:
        totals[name] = totals.get(name, 0) + count
    return tuple(sorted((name, count) for name, count in totals.items() if count))


def dye_names(counts: Counts) -> FrozenSet[str]:
    """槽内存在的染料名称集合；规划只看名称，不关心份数。"""
    return frozenset(name for name, count in counts if count)


@dataclass(frozen=True)
class PieceSpec:
    piece_id: str
    # 该布可接触的染料集合
    compatible: FrozenSet[str]
    # 出槽可能新增的各组染料（每组按染料名 -> 份数保存，空元组表示不新增）
    groups: Tuple[Counts, ...]


class Planner:
    """给定订单的静态信息，回答某状态下哪些动作保证可洗完。"""

    def __init__(self, pieces: Dict[str, PieceSpec]):
        if not pieces:
            raise ValueError("订单至少要有一块布")
        self.pieces = dict(pieces)
        # 每次请求都会新建 Planner；用实例级缓存而不是 lru_cache，
        # 避免把 self（连同订单数据）永久留在进程里
        self._solvable_cache: Dict[Tuple[FrozenSet[str], int, FrozenSet[str]], bool] = {}
        self._actions_cache: Dict[
            Tuple[FrozenSet[str], int, FrozenSet[str]], Tuple[Action, ...]
        ] = {}
        # 同一可解状态下重复建元组很耗内存（最坏约 1M 个键），
        # 超过上限就整个清空重新算；结果正确性不受影响
        self._cache_limit = 200_000

    def _cache_put(self, cache: dict, key, value) -> None:
        if len(cache) >= self._cache_limit:
            cache.clear()
        cache[key] = value

    # ---- 可解性（记忆化，状态键只用染料名集合） ---------------------------

    def is_solvable(self, tank: DyeInput, quota: int,
                    remaining: FrozenSet[str]) -> bool:
        return self._is_solvable(dye_names(normalize_counts(tank)), quota, remaining)

    def _is_solvable(self, present: FrozenSet[str], quota: int,
                     remaining: FrozenSet[str]) -> bool:
        if not remaining:
            return True  # 全部洗完
        key = (present, quota, remaining)
        cached = self._solvable_cache.get(key)
        if cached is not None:
            return cached
        result = bool(self._safe_actions(present, quota, remaining))
        self._cache_put(self._solvable_cache, key, result)
        return result

    # ---- 安全动作清单 -----------------------------------------------------

    def safe_actions(self, tank: DyeInput, quota: int,
                     remaining: FrozenSet[str]) -> Tuple[Action, ...]:
        return self._safe_actions(dye_names(normalize_counts(tank)), quota, remaining)

    def _safe_actions(self, present: FrozenSet[str], quota: int,
                      remaining: FrozenSet[str]) -> Tuple[Action, ...]:
        key = (present, quota, remaining)
        cached = self._actions_cache.get(key)
        if cached is not None:
            return cached

        actions: list[Action] = []

        # 动作一：洗某块布
        for pid in sorted(remaining):
            piece = self.pieces[pid]
            # 槽里若有该布不能接触的染料，就不能洗它
            if present - piece.compatible:
                continue
            # 每一组预填结果都必须导向可解状态（环境任选一组回报）
            branches_ok = True
            for group in piece.groups:
                nxt_present = present | dye_names(group)
                if not self._is_solvable(nxt_present, quota, remaining - {pid}):
                    branches_ok = False
                    break
            if branches_ok:
                actions.append({
                    "type": "wash",
                    "piece_id": pid,
                    # 保留各组的逐种份数，由接口层按请求的响应格式渲染
                    "possible_outcomes": [counts_to_map(g) for g in piece.groups],
                })

        # 动作二：换水（有残留才可换水，清空残留并扣一次额度）
        if present and quota > 0:
            if self._is_solvable(frozenset(), quota - 1, remaining):
                actions.append({"type": "change"})

        result = tuple(actions)
        self._cache_put(self._actions_cache, key, result)
        return result


__all__ = [
    "Planner", "PieceSpec", "Counts", "Tank", "normalize_counts",
    "normalize_tank", "counts_to_map", "counts_to_names", "add_groups",
    "dye_names",
]
