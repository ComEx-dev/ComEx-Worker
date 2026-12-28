from __future__ import annotations

from comex_worker.cli.select import select_many


def test_select_many_moves_with_arrows_and_toggles_multiple_with_space() -> None:
    keys = iter(["down", "space", "down", "space", "up", "space", "space", "enter"])

    selected = select_many(
        ["worker-1", "worker-2", "worker-3"],
        key_reader=lambda: next(keys),
    )

    assert selected == ["worker-2", "worker-3"]


def test_select_many_requires_a_selection_before_enter() -> None:
    keys = iter(["enter", "up", "space", "enter"])

    selected = select_many(
        ["worker-1", "worker-2"],
        key_reader=lambda: next(keys),
    )

    assert selected == ["worker-2"]
