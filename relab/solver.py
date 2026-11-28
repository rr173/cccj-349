"""迁位步骤求解：双向 BFS 搜索“已落位布局”状态空间。

约束（每个中间状态同样成立）：
* 一次只移动一瓶；
* 任意格总体积不超过容量；
* 同一格、同一防泄漏托盘内不得出现不相容类别；
* 封闭格不可进入；中转格可作为中间状态，但目标布局中必须空置；
* 不存在“两瓶同时交换”这种动作——交换只能通过单瓶移动序列完成，
  若没有合法单瓶序列，穷尽后明确返回无解。

双向 BFS 从初始与目标同时扩展，相遇路径即最少步数；同步数下任意方案均可。
规模上限 8 瓶 / 10 格，允许穷尽搜索。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from .rules import Violation, check_layout, normalize_pair


class SolverError(ValueError):
    """输入数据问题（初始/目标布局非法等）。"""


class NoSolutionError(Exception):
    """目标合法但不存在安全的单瓶迁位序列。"""


class SearchLimitExceeded(Exception):
    """穷尽搜索超过节点预算（区分于“已证明无解”）。"""


@dataclass(frozen=True)
class Move:
    bottle_id: str
    from_cell: str
    to_cell: str

    def as_dict(self) -> dict:
        return {"bottle_id": self.bottle_id, "from_cell": self.from_cell, "to_cell": self.to_cell}


@dataclass
class SolverInput:
    bottle_categories: dict[str, str]
    bottle_volumes: dict[str, float]
    cell_capacity: dict[str, float]
    cell_tray: dict[str, str]
    incompatible_pairs: frozenset[tuple[str, str]]
    closed_cells: frozenset[str]
    transit_cells: frozenset[str]
    initial: dict[str, str]
    goal: dict[str, str]
    # 固定瓶（如已领走瓶的归还保留）：在初始与目标中必须同格，
    # 求解时不产生任何移动，但其容量与类别隔离在每个状态中照常占用。
    fixed_bottles: frozenset[str] = frozenset()

    @classmethod
    def build(
        cls,
        bottle_categories: dict[str, str],
        bottle_volumes: dict[str, float],
        cell_capacity: dict[str, float],
        cell_tray: dict[str, str],
        incompatible_raw: list[tuple[str, str]],
        closed_cells: set[str] | frozenset[str],
        transit_cells: set[str] | frozenset[str],
        initial: dict[str, str],
        goal: dict[str, str],
        fixed_bottles: set[str] | frozenset[str] | None = None,
    ) -> "SolverInput":
        pairs = frozenset(normalize_pair(a, b) for a, b in incompatible_raw)
        return cls(
            bottle_categories=dict(bottle_categories),
            bottle_volumes=dict(bottle_volumes),
            cell_capacity=dict(cell_capacity),
            cell_tray=dict(cell_tray),
            incompatible_pairs=pairs,
            closed_cells=frozenset(closed_cells),
            transit_cells=frozenset(transit_cells),
            initial=dict(initial),
            goal=dict(goal),
            fixed_bottles=frozenset(fixed_bottles or ()),
        )


def _state_of(placement: dict[str, str], bottles: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(placement[b] for b in bottles)


def validate_endpoints(data: SolverInput) -> list[Violation]:
    """校验初始与目标布局本身合法，返回违规列表（空=合法）。"""
    violations: list[Violation] = []

    for label, layout in (("initial", data.initial), ("goal", data.goal)):
        if set(layout.keys()) != set(data.bottle_categories.keys()):
            raise SolverError(f"{label} 布局必须为每瓶指定唯一格位")
        unknown = set(layout.values()) - set(data.cell_capacity.keys())
        if unknown:
            raise SolverError(f"{label} 布局引用了不存在的格：{sorted(unknown)}")
        violations.extend(
            Violation(v.code, v.cell_id, f"[{label}] {v.detail}")
            for v in check_layout(
                layout,
                data.bottle_categories,
                data.bottle_volumes,
                data.cell_capacity,
                data.cell_tray,
                data.incompatible_pairs,
                data.closed_cells,
            )
        )

    occupied_transit = sorted({c for c in data.goal.values() if c in data.transit_cells})
    if occupied_transit:
        raise SolverError(f"中转格在目标布局中必须空置，被占用：{occupied_transit}")
    moved_fixed = sorted(b for b in data.fixed_bottles
                         if data.initial.get(b) != data.goal.get(b))
    if moved_fixed:
        raise SolverError(f"固定瓶（归还保留）的初始与目标格位必须相同：{moved_fixed}")
    return violations


# ---------------------------------------------------------------- 预计算

class _Index:
    """把字典/类别检查预编译为整数数组与位掩码，加速内层循环。"""

    def __init__(self, data: SolverInput):
        self.bottles = tuple(sorted(data.bottle_categories.keys()))
        self.cells = tuple(sorted(data.cell_capacity.keys()))
        self.ci = {c: i for i, c in enumerate(self.cells)}
        self.n_b = len(self.bottles)
        self.n_c = len(self.cells)

        self.vol = [data.bottle_volumes[b] for b in self.bottles]
        self.cap = [data.cell_capacity[c] for c in self.cells]
        self.closed = [c in data.closed_cells for c in self.cells]

        # 每瓶的“不相容类别瓶集合”位掩码（不含自身）。
        cats = [data.bottle_categories[b] for b in self.bottles]
        self.incompat_mask = [0] * self.n_b
        for i in range(self.n_b):
            for j in range(self.n_b):
                if i != j and tuple(sorted((cats[i], cats[j]))) in data.incompatible_pairs:
                    self.incompat_mask[i] |= 1 << j

        # 每格的托盘 id（-1 表示无托盘），以及同托盘格掩码。
        tray_of = [data.cell_tray.get(c) for c in self.cells]
        self.tray_cells_mask = [0] * self.n_c
        for k in range(self.n_c):
            if tray_of[k] is None:
                continue
            m = 0
            for k2 in range(self.n_c):
                if tray_of[k2] == tray_of[k]:
                    m |= 1 << k2
            self.tray_cells_mask[k] = m

        # 每瓶理论上可进入的格（容量足够且未封闭），动作只在这些格里枚举。
        self.allowed_cells: list[list[int]] = []
        for i in range(self.n_b):
            ok_cells = []
            for k in range(self.n_c):
                if not self.closed[k] and self.vol[i] <= self.cap[k] + 1e-9:
                    ok_cells.append(k)
            self.allowed_cells.append(ok_cells)
        # 固定瓶（归还保留）不可搬：不为其枚举任何目的格，于是不产生移动，
        # 但其体积与类别仍通过状态编码在每个中间状态中占用原格。
        for i, b in enumerate(self.bottles):
            if b in data.fixed_bottles:
                self.allowed_cells[i] = []

        # 整数状态编码：每瓶占 4 bit（格数 <= 10 < 16），瓶 i 位于第 4*i 位。
        self.shifts = [4 * i for i in range(self.n_b)]
        self.cell_bit = 0xF

    def state_from(self, placement: dict[str, str]) -> int:
        state = 0
        for i, b in enumerate(self.bottles):
            state |= self.ci[placement[b]] << self.shifts[i]
        return state

    def decode(self, state: int) -> list[int]:
        return [(state >> s) & self.cell_bit for s in self.shifts]


def _occupancy(idx: _Index, state: int):
    """从整数状态一次性构建每格/每托盘的瓶掩码与已用体积。"""
    occ_mask = [0] * idx.n_c
    used_vol = [0.0] * idx.n_c
    tray_occ: dict[int, int] = {}
    for i, s in enumerate(idx.shifts):
        cell = (state >> s) & idx.cell_bit
        occ_mask[cell] |= 1 << i
        used_vol[cell] += idx.vol[i]
        tmask = idx.tray_cells_mask[cell]
        if tmask:
            # 以托盘内任一掩码作为托盘 key（同托盘格的掩码相同）。
            tray_occ[tmask] = tray_occ.get(tmask, 0) | (1 << i)
    return occ_mask, used_vol, tray_occ


# ---------------------------------------------------------------- 双向 BFS

def solve(data: SolverInput, max_nodes: int = 300_000) -> list[Move]:
    """求最少步数单瓶迁位序列；无解抛 NoSolutionError，超预算抛 SearchLimitExceeded。"""
    violations = validate_endpoints(data)
    if violations:
        raise SolverError("端点布局存在违规：" + "; ".join(v.detail for v in violations))

    idx = _Index(data)
    start = idx.state_from(data.initial)
    target = idx.state_from(data.goal)
    if start == target:
        return []

    # 前向、反向父指针：state -> (prev_state, (bottle, from_cell, to_cell))
    front_parent: dict[int, tuple] = {start: None}
    back_parent: dict[int, tuple] = {target: None}
    front_frontier = deque([start])
    back_frontier = deque([target])
    front_depth = 0
    back_depth = 0
    explored = 0

    def expand_layer(
        frontier: deque, parent: dict, other: dict, forward: bool
    ) -> list[int]:
        """完整扩展一层，返回本层发现的所有相遇状态。"""
        nonlocal explored
        meets: list[int] = []
        for _ in range(len(frontier)):
            state = frontier.popleft()
            explored += 1
            if explored > max_nodes:
                raise SearchLimitExceeded(
                    f"已探索 {explored} 个状态仍未穷尽，请收紧规模或提高预算"
                )
            occ_mask, used_vol, tray_occ = _occupancy(idx, state)
            for bottle in range(idx.n_b):
                shift = idx.shifts[bottle]
                current = (state >> shift) & idx.cell_bit
                bad = idx.incompat_mask[bottle]
                vol = idx.vol[bottle]
                for dest in idx.allowed_cells[bottle]:
                    if dest == current:
                        continue
                    # 容量、同格不相容、同托盘不相容，全部 O(1) 位运算。
                    if used_vol[dest] + vol > idx.cap[dest] + 1e-9:
                        continue
                    if bad & occ_mask[dest]:
                        continue
                    tmask = idx.tray_cells_mask[dest]
                    if tmask and (bad & tray_occ.get(tmask, 0)):
                        continue
                    nxt = (state & ~(idx.cell_bit << shift)) | (dest << shift)
                    if nxt in parent:
                        continue
                    if forward:
                        move = (bottle, current, dest)
                    else:
                        # 反向边按正向时间方向记录：dest -> current。
                        move = (bottle, dest, current)
                    parent[nxt] = (state, move)
                    if nxt in other:
                        meets.append(nxt)
                    else:
                        frontier.append(nxt)
        return meets

    best_meet: int | None = None
    best_len = None
    while front_frontier and back_frontier:
        # 扩展较小的一层；一层结束后再评估相遇，保证相遇路径为最短。
        if len(front_frontier) <= len(back_frontier):
            meets = expand_layer(front_frontier, front_parent, back_parent, True)
            front_depth += 1
        else:
            meets = expand_layer(back_frontier, back_parent, front_parent, False)
            back_depth += 1

        if meets:
            total = front_depth + back_depth
            if best_len is None or total < best_len:
                best_len = total
                best_meet = meets[0]
            break

    if best_meet is None:
        raise NoSolutionError("目标布局合法，但不存在满足全部隔离/容量约束的单瓶迁位序列（已穷尽搜索）")

    meet = best_meet
    # 回溯：start -> meet（前向父链），meet -> target（反向父链）。
    forward_moves: list[tuple] = []
    s = meet
    while front_parent[s] is not None:
        prev, move = front_parent[s]
        forward_moves.append(move)
        s = prev
    forward_moves.reverse()

    backward_moves: list[tuple] = []
    s = meet
    while back_parent[s] is not None:
        _nxt, move = back_parent[s]   # move 已按正向方向书写
        backward_moves.append(move)
        s = _nxt

    raw_moves = forward_moves + backward_moves
    return [
        Move(idx.bottles[b], idx.cells[f], idx.cells[t])
        for (b, f, t) in raw_moves
    ]
