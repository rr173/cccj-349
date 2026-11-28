"""隔离与容量规则引擎（纯函数，不依赖数据库）。

规则来源完全是调用方传入的数据：
* 不相容类别对集合；
* 格容量；
* 格 -> 托盘映射（同一防泄漏托盘内也不允许不相容类别共存）。

本模块不知道、也不推断任何真实化学品性质。
"""
from __future__ import annotations

from dataclasses import dataclass

# 违反规则的原因码。
CLOSED_CELL = "closed_cell"
OVER_CAPACITY = "over_capacity"
INCOMPATIBLE_IN_CELL = "incompatible_in_cell"
INCOMPATIBLE_IN_TRAY = "incompatible_in_tray"


@dataclass(frozen=True)
class Violation:
    code: str
    cell_id: str
    detail: str

    def as_dict(self) -> dict:
        return {"code": self.code, "cell_id": self.cell_id, "detail": self.detail}


def _incompatible(cat_a: str, cat_b: str, incompat: frozenset[tuple[str, str]]) -> bool:
    if cat_a == cat_b:
        return False
    pair = tuple(sorted((cat_a, cat_b)))
    return pair in incompat


def check_layout(
    placements: dict[str, str],
    bottle_categories: dict[str, str],
    bottle_volumes: dict[str, float],
    cell_capacity: dict[str, float],
    cell_tray: dict[str, str],
    incompatible_pairs: frozenset[tuple[str, str]],
    closed_cells: frozenset[str] = frozenset(),
) -> list[Violation]:
    """检查一个完整落位布局是否合法。

    placements: bottle_id -> cell_id（只包含已落位的瓶）。
    返回所有违规；空列表表示合法。
    """
    violations: list[Violation] = []

    # 按格聚合：类别集合、瓶列表、总体积。
    cell_bottles: dict[str, list[str]] = {}
    for bottle_id, cell_id in placements.items():
        cell_bottles.setdefault(cell_id, []).append(bottle_id)

    for cell_id, bottles in cell_bottles.items():
        if cell_id in closed_cells:
            violations.append(Violation(CLOSED_CELL, cell_id, "封闭格内存在已落位瓶"))
            # 封闭格仍继续做其余检查，一次性把问题报全。

        total_volume = sum(bottle_volumes[b] for b in bottles)
        capacity = cell_capacity.get(cell_id)
        if capacity is None:
            violations.append(Violation(CLOSED_CELL, cell_id, "格不存在"))
            continue
        if total_volume > capacity + 1e-9:
            violations.append(
                Violation(
                    OVER_CAPACITY,
                    cell_id,
                    f"总体积 {total_volume:g} 超过容量 {capacity:g}",
                )
            )

        # 同格不相容。
        cats = [bottle_categories[b] for b in bottles]
        found_cell_pair = _find_incompatible_pair(bottles, cats, incompatible_pairs)
        if found_cell_pair:
            b1, b2 = found_cell_pair
            violations.append(
                Violation(
                    INCOMPATIBLE_IN_CELL,
                    cell_id,
                    f"瓶 {b1}({bottle_categories[b1]}) 与 {b2}({bottle_categories[b2]}) 在同一格内不相容",
                )
            )

    # 同托盘不相容：按托盘聚合其下所有格的瓶。
    tray_bottles: dict[str, list[str]] = {}
    for cell_id, bottles in cell_bottles.items():
        tray_id = cell_tray.get(cell_id)
        if tray_id is not None:
            tray_bottles.setdefault(tray_id, []).extend(bottles)

    for tray_id, bottles in tray_bottles.items():
        cats = [bottle_categories[b] for b in bottles]
        found = _find_incompatible_pair(bottles, cats, incompatible_pairs)
        if found:
            b1, b2 = found
            involved_cells = sorted({placements[b1], placements[b2]})
            violations.append(
                Violation(
                    INCOMPATIBLE_IN_TRAY,
                    involved_cells[0],
                    f"托盘 {tray_id} 内瓶 {b1} 与 {b2} 不相容（格 {involved_cells[0]} / {involved_cells[-1]}）",
                )
            )

    return violations


def _find_incompatible_pair(
    bottles: list[str], categories: list[str], incompat: frozenset[tuple[str, str]]
) -> tuple[str, str] | None:
    for i in range(len(bottles)):
        for j in range(i + 1, len(bottles)):
            if _incompatible(categories[i], categories[j], incompat):
                return bottles[i], bottles[j]
    return None


def can_place_in_cell(
    bottle_id: str,
    cell_id: str,
    settled: dict[str, str],
    bottle_categories: dict[str, str],
    bottle_volumes: dict[str, float],
    cell_capacity: dict[str, float],
    cell_tray: dict[str, str],
    incompatible_pairs: frozenset[tuple[str, str]],
    closed_cells: frozenset[str] = frozenset(),
) -> tuple[bool, str]:
    """判断把一瓶放入某格（其余瓶按 settled 已落位）是否合法。

    settled 中不得再包含该瓶本身。返回 (是否合法, 原因说明)。
    """
    if cell_id not in cell_capacity:
        return False, f"格 {cell_id} 不存在"
    if cell_id in closed_cells:
        return False, f"格 {cell_id} 已封闭"

    cat = bottle_categories[bottle_id]
    vol = bottle_volumes[bottle_id]

    # 容量。
    used = sum(bottle_volumes[b] for b, c in settled.items() if c == cell_id)
    if used + vol > cell_capacity[cell_id] + 1e-9:
        return False, f"格 {cell_id} 容量不足：已用 {used:g} + 瓶 {vol:g} > 容量 {cell_capacity[cell_id]:g}"

    # 同格不相容。
    for other, other_cell in settled.items():
        if other_cell == cell_id and _incompatible(cat, bottle_categories[other], incompatible_pairs):
            return False, f"与同格瓶 {other}（类别 {bottle_categories[other]}）不相容"

    # 同托盘不相容。
    tray_id = cell_tray.get(cell_id)
    if tray_id is not None:
        for other, other_cell in settled.items():
            other_tray = cell_tray.get(other_cell)
            if other_tray == tray_id and _incompatible(cat, bottle_categories[other], incompatible_pairs):
                return False, (
                    f"与托盘 {tray_id} 内瓶 {other}（类别 {bottle_categories[other]}，格 {other_cell}）不相容"
                )

    return True, ""


def normalize_pair(a: str, b: str) -> tuple[str, str]:
    """不相容类别对规范化（无向、去重）。"""
    x, y = sorted((a, b))
    return x, y
