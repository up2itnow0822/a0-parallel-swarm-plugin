import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from swarmbudget import BudgetExceededError
from swarmbudget.ledger import Attribution, SpendLedger


def test_legacy_ledger_spend_is_preserved(tmp_path):
    path = tmp_path / "spend.sqlite"
    path.touch(mode=0o600)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE spend (id INTEGER PRIMARY KEY, usd TEXT NOT NULL)")
        db.execute("INSERT INTO spend VALUES (1, '0.75')")
    ledger = SpendLedger(path, Decimal("1"), agent_ceiling=Decimal("0.50"))
    assert ledger.attribution_report() == []
    event = Attribution("worker", "turn", "task", "fixture/text", 1, 1)
    ledger.reserve(Decimal("0.25"), event)
    with pytest.raises(BudgetExceededError, match="Installation"):
        ledger.reserve(Decimal("0.01"), event)
    assert [row["usd"] for row in ledger.attribution_report()] == ["0.25"]


@pytest.mark.parametrize("unsafe", ["file_mode", "directory_mode", "file_symlink", "dir_symlink", "sidecar", "hardlink"])
def test_rejects_unsafe_ledger_paths(tmp_path, unsafe):
    parent = tmp_path / "ledger"
    parent.mkdir(mode=0o700)
    path = parent / "spend.sqlite"
    if unsafe == "file_mode":
        path.touch(mode=0o644)
        path.chmod(0o644)
    elif unsafe == "directory_mode":
        parent.chmod(0o755)
    elif unsafe == "dir_symlink":
        shortcut = tmp_path / "shortcut"
        shortcut.symlink_to(parent, target_is_directory=True)
        path = shortcut / path.name
    else:
        target = tmp_path / "untouched"
        target.touch(mode=0o600)
        if unsafe == "sidecar":
            path.with_suffix(".sqlite-journal").symlink_to(target)
        elif unsafe == "hardlink":
            os.link(target, path)
        else:
            path.symlink_to(target)
    ledger = SpendLedger(path, Decimal("1"))
    with pytest.raises(BudgetExceededError, match="ledger unavailable"):
        ledger.reserve(Decimal("0.25"))
    if unsafe in {"sidecar", "file_symlink", "hardlink"}:
        assert target.read_bytes() == b""


def test_scoped_limits_commit_atomically_across_connections(tmp_path):
    ledger = SpendLedger(
        tmp_path / "spend.sqlite", Decimal("5"),
        agent_ceiling=Decimal("1"), turn_ceiling=Decimal("1"),
    )

    def attempt(agent, turn):
        try:
            ledger.reserve(Decimal("0.60"), Attribution(agent, turn, "task", "fixture/text", 1, 1))
        except BudgetExceededError as exc:
            return str(exc)
        return "accepted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda agent: attempt(agent, "shared-turn"), ("one", "two")))
    assert sorted(results) == ["Turn USD ceiling exhausted", "accepted"]
    winner = ("one", "two")[results.index("accepted")]
    loser = ("two", "one")[results.index("accepted")]
    assert attempt(winner, "new-turn") == "Agent USD ceiling exhausted"
    assert attempt(loser, "new-turn") == "accepted"
    assert len(ledger.attribution_report()) == 2


def test_rejects_symlinked_ancestor_before_creating_directories(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    ledger = SpendLedger(alias / "new" / "private" / "spend.sqlite", Decimal("1"))

    with pytest.raises(BudgetExceededError, match="ledger unavailable"):
        ledger.reserve(Decimal("0.25"))

    assert not (real / "new").exists()


def test_creates_each_missing_directory_with_private_mode(tmp_path):
    path = tmp_path / "first" / "second" / "spend.sqlite"
    previous = os.umask(0o002)
    try:
        SpendLedger(path, Decimal("1")).reserve(Decimal("0.25"))
    finally:
        os.umask(previous)

    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700


def test_turn_rejection_rolls_back_the_agent_debit_and_new_schema(tmp_path):
    path = tmp_path / "spend.sqlite"
    event = Attribution("agent", "turn", "task", "fixture/text", 1, 1)
    ledger = SpendLedger(path, Decimal("1"), agent_ceiling=Decimal("1"), turn_ceiling=Decimal("0"))

    with pytest.raises(BudgetExceededError, match="Turn USD"):
        ledger.reserve(Decimal("1"), event)

    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == []
    healthy = SpendLedger(path, Decimal("1"), agent_ceiling=Decimal("1"), turn_ceiling=Decimal("1"))
    healthy.reserve(Decimal("1"), event)
    assert len(healthy.attribution_report()) == 1
