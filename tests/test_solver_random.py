"""双向 BFS 与独立朴素参考实现的随机对照测试。"""
import random

from relab.rules import check_layout, normalize_pair
from relab.solver import NoSolutionError, SolverInput, solve


def _reference_solve(data: SolverInput):
    """朴素单向 BFS（独立实现，用于交叉验证最少步数）。"""
    from collections import deque

    bottles = tuple(sorted(data.bottle_categories))
    cells = tuple(sorted(data.cell_capacity))
    start = tuple(data.initial[b] for b in bottles)
    target = tuple(data.goal[b] for b in bottles)
    if start == target:
        return 0
    parent = {start: None}
    q = deque([start])
    while q:
        state = q.popleft()
        settled = {bottles[i]: state[i] for i in range(len(bottles))}
        for i, b in enumerate(bottles):
            trial = {x: c for x, c in settled.items() if x != b}
            for dest in cells:
                if dest == state[i]:
                    continue
                v = check_layout(
                    {**trial, b: dest},
                    data.bottle_categories, data.bottle_volumes,
                    data.cell_capacity, data.cell_tray, data.incompatible_pairs,
                    data.closed_cells,
                )
                if v:
                    continue
                nxt = list(state)
                nxt[i] = dest
                nxt = tuple(nxt)
                if nxt in parent:
                    continue
                parent[nxt] = state
                if nxt == target:
                    # 回溯计长。
                    length, cur = 1, nxt
                    while parent[cur] != start:
                        cur = parent[cur]
                        length += 1
                    return length
                q.append(nxt)
    return None  # 无解


def _random_scenario(rng: random.Random):
    n_b = rng.randint(2, 5)
    n_c = rng.randint(n_b, 7)
    bottles = [f"b{i}" for i in range(n_b)]
    cells = [f"c{i}" for i in range(n_c)]
    cats_pool = ["A", "B", "C", "D"]
    cats = {b: rng.choice(cats_pool) for b in bottles}
    vols = {b: rng.randint(1, 3) for b in bottles}
    caps = {c: rng.randint(2, 7) for c in cells}
    pairs = set()
    for _ in range(rng.randint(0, 3)):
        x, y = rng.sample(cats_pool, 2)
        pairs.add(normalize_pair(x, y))
    cell_tray = {}
    if rng.random() < 0.5:
        members = rng.sample(cells, rng.randint(2, min(3, n_c)))
        for m in members:
            cell_tray[m] = "tray_1"
    # 至少保留一个未封闭、非中转格。
    closed = frozenset(rng.sample(cells[:-1], 1)) if rng.random() < 0.3 and n_c >= 2 else frozenset()
    open_cells = [c for c in cells if c not in closed]
    transit = frozenset(rng.sample(open_cells[1:], 1)) if rng.random() < 0.5 and len(open_cells) >= 2 else frozenset()

    def random_layout(allowed):
        return {b: rng.choice(allowed) for b in bottles}

    initial = random_layout(open_cells)
    goal = random_layout([c for c in open_cells if c not in transit])
    data = SolverInput.build(
        cats, vols, caps, cell_tray, list(pairs), closed, transit, initial, goal,
    )
    # 端点必须本身合法，否则跳过。
    if check_layout(initial, cats, vols, caps, cell_tray, frozenset(pairs), closed):
        return None
    if check_layout(goal, cats, vols, caps, cell_tray, frozenset(pairs), closed):
        return None
    return data


def test_bidirectional_matches_reference_on_random_cases():
    rng = random.Random(20261128)
    checked = 0
    solvable = 0
    for _ in range(300):
        data = _random_scenario(rng)
        if data is None:
            continue
        checked += 1
        ref = _reference_solve(data)
        try:
            moves = solve(data, max_nodes=500_000)
        except NoSolutionError:
            assert ref is None, f"双向 BFS 判无解但参考实现有解：{data.initial}->{data.goal}"
            continue
        assert ref is not None, "双向 BFS 给出方案但参考实现判无解"
        solvable += 1
        assert len(moves) == ref, f"步数不一致：{len(moves)} != {ref}"
        # 重放校验每一步合法。
        state = dict(data.initial)
        for m in moves:
            assert state[m.bottle_id] == m.from_cell
            state[m.bottle_id] = m.to_cell
            assert check_layout(
                state, data.bottle_categories, data.bottle_volumes,
                data.cell_capacity, data.cell_tray, data.incompatible_pairs,
                data.closed_cells,
            ) == []
        assert state == data.goal
    assert checked >= 100
    assert solvable >= 20
