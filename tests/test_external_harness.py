"""Run the standalone guard from a caller outside Agent Zero."""

import json
import subprocess
import sys

import pytest


def replay(path):
    rates = path / "rates.json"
    rates.write_text(json.dumps({"fixture/text": {"input_per_1m": 1000, "output_per_1m": 1000}}))
    guard = [
        sys.executable, "-m", "swarmbudget.cli",
        "--max-tokens", "1000", "--max-cost-usd", "1",
        "--agent-max-cost-usd", "0.06", "--turn-max-cost-usd", "0.08",
        "--ledger", str(path / "spend.sqlite"),
        "--rates", str(rates),
    ]
    dispatched = []

    def pre_dispatch(agent, turn):
        event = {
            "task_id": "fixture-task", "agent_id": agent, "turn_id": turn,
            "model": "fixture/text", "input_tokens": 20, "output_tokens": 30,
        }
        result = subprocess.run(
            guard, input=json.dumps(event) + "\n",
            text=True, capture_output=True, timeout=10,
        )
        assert result.returncode in (0, 1), result.stderr
        response = json.loads(result.stdout)
        if result.returncode == 0:
            assert response["status"] == "accepted"
            dispatched.append((agent, turn))  # Synthetic stand-in for provider dispatch.
            return "accepted"
        return response["reason"]

    outcomes = [
        pre_dispatch("worker-a", "turn-1"),
        pre_dispatch("worker-a", "turn-2"),
        pre_dispatch("worker-b", "turn-1"),
        pre_dispatch("worker-b", "turn-2"),
    ]
    result = subprocess.run(
        [*guard, "--attribution"], input="", text=True, check=True, capture_output=True, timeout=10,
    )
    return outcomes, dispatched, json.loads(result.stdout)["attribution"]


def test_external_pre_dispatch_and_persistence(tmp_path):
    outcomes, dispatched, attribution = replay(tmp_path)
    assert outcomes == [
        "accepted", "Agent USD ceiling exhausted", "Turn USD ceiling exhausted", "accepted",
    ]
    assert dispatched == [("worker-a", "turn-1"), ("worker-b", "turn-2")]
    assert [(row["agent_id"], row["turn_id"], row["usd"]) for row in attribution] == [
        ("worker-a", "turn-1", "0.05"), ("worker-b", "turn-2", "0.05"),
    ]
    assert all(row["model"] == "fixture/text" and row["output_tokens"] == 30 for row in attribution)
    print(json.dumps({"outcomes": outcomes, "synthetic_dispatches": dispatched, "attribution": attribution}))


@pytest.mark.parametrize("args", [["--agent-max-cost-usd", "0.01"], ["--attribution"]])
def test_scoped_cli_requires_ledger(args):
    result = subprocess.run(
        [sys.executable, "-m", "swarmbudget.cli", "--max-tokens", "1", "--max-cost-usd", "1", *args],
        input="", text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 2
    assert "require --ledger" in result.stderr


REQUEST = '{"task_id":"t","agent_id":"a","turn_id":"r","model":"fixture/text","input_tokens":20,"output_tokens":30}\n'


@pytest.mark.parametrize("data", ["", REQUEST * 2, REQUEST + "bad json\n"])
def test_ledger_rejects_wrong_event_count_before_reserving(tmp_path, data):
    ledger = tmp_path / "spend.sqlite"
    result = subprocess.run(
        [sys.executable, "-m", "swarmbudget.cli", "--max-tokens", "100", "--max-cost-usd", "1",
         "--ledger", str(ledger)],
        input=data, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 2
    assert not ledger.exists()


def test_cli_honors_decimal_ceiling_below_next_reservation(tmp_path):
    ledger = tmp_path / "spend.sqlite"
    rates = tmp_path / "rates.json"
    rates.write_text(json.dumps({"fixture/text": {"input_per_1m": 1000, "output_per_1m": 1000}}))
    result = subprocess.run(
        [sys.executable, "-m", "swarmbudget.cli", "--max-tokens", "100",
         "--max-cost-usd", "0.04999999999999999999", "--ledger", str(ledger), "--rates", str(rates)],
        input=REQUEST, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 1
    assert json.loads(result.stdout)["status"] == "budget_exceeded"
    assert not ledger.exists()
