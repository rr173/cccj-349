"""求解器单元测试：最少步数、中转、无解、交换不能当作同时完成。"""
import pytest

from relab.solver import NoSolutionError, SolverError, SolverInput, solve, validate_endpoints


def make_input(initial, goal, *, capacities=None, trays=None, incompat=None,
               closed=None, transit_cells=None, bottles=None):
    if bottles is None:
        bottles = {"b1": ("A", 1), "b2": ("B", 1), "b3": ("C", 1)}
    cats = {b: c for b, (c, _v) in bottles.items()}
    vols = {b: v for b, (_c, v) in bottles.items()}
    cells = capacities or {"c1": 2, "c2": 2, "c3": 2}
    cell_tray = {}
    if trays:
        for i, members in enumerate(trays):
            for m in members:
                cell_tray[m] = f"tray_{i}"
    return SolverInput.build(
        cats, vols, cells, cell_tray, incompat or [],
        frozenset(closed or ()), frozenset(transit_cells or ()), initial, goal,
    )


def test_already_at_goal():
    data = make_input({"b1": "c1", "b2": "c2", "b3": "c3"},
                      {"b1": "c1", "b2": "c2", "b3": "c3"})
    assert solve(data) == []


def test_simple_move_minimal_steps():
    data = make_input({"b1": "c1", "b2": "c1", "b3": "c2"},
                      {"b1": "c1", "b2": "c3", "b3": "c2"})
    moves = solve(data)
    assert len(moves) == 1
    assert (moves[0].bottle_id, moves[0].from_cell, moves[0].to_cell) == ("b2", "c1", "c3")


def test_swap_requires_buffer_and_is_sequential():
    # 两瓶要交换格位；c3 是中转空格。每一步只能动一瓶。
    bottles = {"b1": ("A", 1), "b2": ("C", 1)}
    data = make_input(
        {"b1": "c1", "b2": "c2"},
        {"b1": "c2", "b2": "c1"},
        capacities={"c1": 1, "c2": 1, "c3": 2},
        transit_cells={"c3"},
        bottles=bottles,
    )
    moves = solve(data)
    assert len(moves) == 3
    # 不存在任何一步同时移动两瓶；每步 from/to 必须合法。
    state = dict(data.initial)
    for m in moves:
        assert state[m.bottle_id] == m.from_cell
        state[m.bottle_id] = m.to_cell
    assert state == data.goal


def test_swap_without_buffer_is_no_solution():
    bottles = {"b1": ("A", 1), "b2": ("C", 1)}
    # 两格容量均为 1，没有第三格，交换不可达。
    data = make_input(
        {"b1": "c1", "b2": "c2"},
        {"b1": "c2", "b2": "c1"},
        capacities={"c1": 1, "c2": 1},
        bottles=bottles,
    )
    with pytest.raises(NoSolutionError):
        solve(data)


def test_incompatible_cannot_share_cell_intermediate():
    bottles = {"b1": ("A", 1), "b2": ("B", 1), "b3": ("C", 1)}
    # A/B 不相容，交换 c1/c2，c3 被 C 占用但容量 2 可作缓冲。
    data = make_input(
        {"b1": "c1", "b2": "c2", "b3": "c3"},
        {"b1": "c2", "b2": "c1", "b3": "c3"},
        capacities={"c1": 2, "c2": 2, "c3": 2},
        incompat=[("A", "B")],
        bottles=bottles,
    )
    moves = solve(data)
    # 逐步重放，任何中间状态都不得违规。
    from relab.rules import check_layout
    state = dict(data.initial)
    for m in moves:
        state[m.bottle_id] = m.to_cell
        v = check_layout(state, data.bottle_categories, data.bottle_volumes,
                         data.cell_capacity, data.cell_tray, data.incompatible_pairs)
        assert v == []
    assert state == data.goal


def test_capacity_blocks_move_but_alternative_exists():
    bottles = {"b1": ("A", 3), "b2": ("B", 2)}
    data = make_input(
        {"b1": "c1", "b2": "c2"},
        {"b1": "c2", "b2": "c1"},
        capacities={"c1": 3, "c2": 3, "c3": 5},
        transit_cells={"c3"},
        bottles=bottles,
    )
    moves = solve(data)
    state = dict(data.initial)
    for m in moves:
        state[m.bottle_id] = m.to_cell
        used = sum(bottles[b][1] for b, c in state.items() if c == m.to_cell)
        assert used <= data.cell_capacity[m.to_cell] + 1e-9
    assert state == data.goal


def test_goal_into_transit_cell_rejected():
    data = make_input({"b1": "c1", "b2": "c2", "b3": "c3"},
                      {"b1": "c3", "b2": "c1", "b3": "c2"},
                      transit_cells={"c3"})
    with pytest.raises(SolverError):
        validate_endpoints(data)


def test_closed_cell_cannot_be_entered():
    bottles = {"b1": ("A", 1), "b2": ("C", 1)}
    # 两瓶交换、两格容量均为 1，唯一缓冲格 c2 被封闭 => 不可达。
    data = make_input(
        {"b1": "c1", "b2": "c3"},
        {"b1": "c3", "b2": "c1"},
        capacities={"c1": 1, "c2": 2, "c3": 1},
        closed={"c2"},
        bottles=bottles,
    )
    with pytest.raises(NoSolutionError):
        solve(data)


def test_illegal_goal_rejected():
    # 目标把不相容的 A、B 放进同一格。
    bottles = {"b1": ("A", 1), "b2": ("B", 1), "b3": ("C", 1)}
    data = make_input(
        {"b1": "c1", "b2": "c2", "b3": "c3"},
        {"b1": "c1", "b2": "c1", "b3": "c2"},
        bottles=bottles,
        incompat=[("A", "B")],
    )
    violations = validate_endpoints(data)
    assert any(v.code == "incompatible_in_cell" for v in violations)


def test_over_capacity_goal_rejected():
    bottles = {"b1": ("A", 4), "b2": ("B", 1)}
    data = make_input(
        {"b1": "c1", "b2": "c2"},
        {"b1": "c2", "b2": "c2"},
        capacities={"c1": 4, "c2": 2},
        bottles=bottles,
    )
    violations = validate_endpoints(data)
    assert any(v.code == "over_capacity" for v in violations)
