"""请求/响应 Pydantic 模型与开单校验。

同一张单可以交替使用两种格式：
- 旧格式（默认）：染料用逐份名称列表，如 ["A", "A", "B"]；
- 计数格式：染料用"名称 -> 正整数份数"的映射，如 {"A": 2, "B": 1}。
请求里两种格式都可直接使用；响应格式由 `format=counts`（查询参数或请求体
同名字段）选择，未指定时沿用旧默认（逐份名称列表）。
"""

from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from .db import MAX_DYES, MAX_PIECES, MAX_QUOTA
from .planner import PieceSpec, Counts, counts_to_names, normalize_counts

# 计数格式下每种染料至少支持 100 万份；上限只防误用天文数字
MAX_COUNT = 1_000_000_000

CountValue = Annotated[int, Field(strict=True, ge=0, le=MAX_COUNT)]
# 一组染料既可以是旧格式的名称列表，也可以是计数格式的映射
GroupIn = Union[List[str], Dict[str, CountValue]]
DyeMap = Dict[str, CountValue]


def _check_dyes_in_order(values: List[str]) -> List[str]:
    """校验旧格式列表中出现的染料名（单组校验用）。"""
    out: List[str] = []
    for v in values:
        if not isinstance(v, str):
            raise ValueError("染料名必须是字符串")
        name = v.strip()
        if not name:
            raise ValueError("染料名不能为空")
        out.append(name)
    return out


def _group_to_counts(group: GroupIn) -> Counts:
    """把一组请求染料统一成计数表示；份数为 0 的染料等价于未出现。"""
    if isinstance(group, dict):
        # 保留原样的名称校验交给 normalize_counts，错误信息更具体
        return normalize_counts(group)
    return normalize_counts(_check_dyes_in_order(group))


def _group_names(group: GroupIn) -> List[str]:
    return [name for name, _ in _group_to_counts(group)]


class PieceIn(BaseModel):
    piece_id: Optional[str] = Field(
        default=None, description="布编号；留空则按开单顺序生成 p1..pN")
    compatible_dyes: List[str] = Field(
        ..., description="该布可接触的染料（无染料的空槽任何布都可洗）")
    outcome_groups: List[GroupIn] = Field(
        ..., min_length=1,
        description="出槽可能新增的各组染料；每项可为逐份名称列表（旧格式）"
                    "或染料名到正整数份数的映射（计数格式）。空数组/空对象表示"
                    "该组不新增染料")

    @field_validator("piece_id")
    @classmethod
    def _non_empty_id(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not v.strip():
            raise ValueError("piece_id 不能为空串")
        return v.strip() if v is not None else v

    @field_validator("compatible_dyes")
    @classmethod
    def _strip(cls, v):
        if v is None:
            return v
        return _check_dyes_in_order(v)

    @model_validator(mode="after")
    def _validate_groups(self) -> "PieceIn":
        for group in self.outcome_groups:
            try:
                _group_to_counts(group)
            except ValueError as exc:
                raise ValueError(f"预填组 {group!r} 无效：{exc}") from exc
        return self


def _normalize_initial_tank(value: Any) -> Counts:
    if isinstance(value, list):
        value = _check_dyes_in_order(value)
    try:
        return normalize_counts(value)
    except ValueError as exc:
        raise ValueError(f"initial_tank 无效：{exc}") from exc


class OrderIn(BaseModel):
    initial_tank: Union[DyeMap, List[str]] = Field(
        default_factory=dict,
        description="槽内已有的染料及数量。计数格式如 {\"A\": 2}；"
                    "旧格式为逐份名称列表，如 [\"A\", \"A\"]")
    water_changes: int = Field(..., ge=0, le=MAX_QUOTA, description="可换水次数")
    pieces: List[PieceIn] = Field(..., min_length=1, max_length=MAX_PIECES)

    @model_validator(mode="after")
    def _validate(self) -> "OrderIn":
        ids = [p.piece_id for p in self.pieces if p.piece_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("piece_id 不能重复")

        all_dyes: set[str] = set()
        for name, _ in _normalize_initial_tank(self.initial_tank):
            if not name:
                raise ValueError("染料名不能为空")
            all_dyes.add(name)
        for p in self.pieces:
            all_dyes.update(p.compatible_dyes)
            for group in p.outcome_groups:
                all_dyes.update(name for name, _ in _group_to_counts(group))
        if len(all_dyes) > MAX_DYES:
            raise ValueError(
                f"全单最多 {MAX_DYES} 种染料，当前出现 {len(all_dyes)} 种：{sorted(all_dyes)}")
        return self

    def to_specs(self) -> list[PieceSpec]:
        specs: list[PieceSpec] = []
        for idx, p in enumerate(self.pieces, start=1):
            pid = p.piece_id or f"p{idx}"
            # 去重预填组：按"染料名 -> 份数"完全相同视为同一组，
            # 份数不同仍是不同组，保留首次出现顺序
            seen: set[Counts] = set()
            groups: list[Counts] = []
            for group in p.outcome_groups:
                norm = _group_to_counts(group)
                if norm not in seen:
                    seen.add(norm)
                    groups.append(norm)
            specs.append(PieceSpec(
                piece_id=pid,
                compatible=frozenset(p.compatible_dyes),
                groups=tuple(groups),
            ))
        return specs


class WashIn(BaseModel):
    piece_id: str = Field(..., min_length=1)
    format: Optional[Literal["counts"]] = Field(
        default=None, description="响应格式；counts 表示计数映射（优先级高于查询参数）")


class ReportIn(BaseModel):
    piece_id: str = Field(..., min_length=1)
    added_dyes: Union[DyeMap, List[str]] = Field(
        ...,
        description="该布出槽实际新增的染料。计数格式如 {\"A\": 2}，旧格式为逐份"
                    "名称列表如 [\"A\", \"A\"]；空对象/空列表表示无新增。"
                    "必须与开单时预填的某一组完全相同（同一染料名的份数相等）")
    format: Optional[Literal["counts"]] = Field(
        default=None, description="响应格式；counts 表示计数映射（优先级高于查询参数）")

    @field_validator("added_dyes")
    @classmethod
    def _valid_added(cls, v):
        if isinstance(v, list):
            v = _check_dyes_in_order(v)
        try:
            normalize_counts(v)
        except ValueError as exc:
            raise ValueError(f"added_dyes 无效：{exc}") from exc
        return v

    def to_counts(self) -> Counts:
        return normalize_counts(self.added_dyes)


class ChangeIn(BaseModel):
    format: Optional[Literal["counts"]] = Field(
        default=None, description="响应格式；counts 表示计数映射（优先级高于查询参数）")


__all__ = [
    "OrderIn", "PieceIn", "WashIn", "ReportIn", "ChangeIn",
    "MAX_COUNT", "counts_to_names",
]
