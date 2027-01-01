import sys
import asyncio
import io
from types import SimpleNamespace

import pytest
from agent import Agent
from usr.plugins.parallel_swarm.python.helpers.finops import BudgetedModel, ModelBudgetStop, bind_budget
from usr.plugins.parallel_swarm.python.helpers.model_router import TaskComplexity
from usr.plugins.parallel_swarm.python.helpers.swarm import SwarmOrchestrator, SwarmTask, TaskStatus
from usr.plugins.parallel_swarm.swarmbudget import BudgetExceededError, ModelRate, RequestBudget
from swarmbudget.cli import main


class FixtureModel:
    kwargs = {"max_tokens": 25}

    def __init__(self, name):
        self.model_name = name
        self.calls = []

    async def unified_turn(self, **kwargs):
        self.calls.append(kwargs)
        return "ok"

    unified_call = unified_turn


async def test_mid_run_token_stop_blocks_provider_call():
    model = FixtureModel("fixture/text")
    budget = RequestBudget(124)
    wrapped = BudgetedModel(model, budget, "job", 124)
    await wrapped.unified_turn()
    with pytest.raises(ModelBudgetStop, match="Token budget"):
        await wrapped.unified_turn(user_message="next turn exceeds the available tokens")
    assert len(model.calls) == 1
    assert model.calls[0]["max_tokens"] == 25
    assert model.calls[0]["a0_retry_attempts"] == 0


async def test_price_unknown_and_unsupported_transport_stop_before_provider():
    model = FixtureModel("fixture/unpriced")
    wrapped = BudgetedModel(model, RequestBudget(1000, 1), "job", 1000)
    with pytest.raises(ModelBudgetStop, match="No USD rate"):
        await wrapped.unified_call()
    with pytest.raises(ModelBudgetStop, match="chat-completions"):
        await wrapped.unified_call(a0_api_mode="responses")
    assert model.calls == []


async def test_chat_downgrades_during_same_task():
    expensive = FixtureModel("fixture/premium")
    cheap = FixtureModel("fixture/cheap")
    expensive.kwargs = {"max_tokens": 25, "api_key": "fixture-scoped-key"}
    def copy_model(*, update):
        assert update["model_name"] == cheap.model_name
        assert update["kwargs"]["api_key"] == "fixture-scoped-key"
        return cheap
    expensive.model_copy = copy_model
    agent = SimpleNamespace(get_chat_model=lambda: expensive, get_utility_model=lambda: cheap)
    rates = {
        expensive.model_name: ModelRate(10, 10, "moderate"),
        cheap.model_name: ModelRate(1, 1, "simple"),
    }
    budget = RequestBudget(1000, 0.00075, rates=rates)
    task = SwarmTask(id="job", description="test", message="", token_budget=1000)
    bind_budget(agent, task, budget, {"simple": cheap.model_name})
    await agent.get_chat_model().unified_turn()
    await agent.get_chat_model().unified_turn()
    assert len(expensive.calls) == len(cheap.calls) == 1


async def test_cancel_stops_active_monologue_and_releases_resources(mock_agent, monkeypatch):
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def monologue(self):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(Agent, "monologue", monologue)
    orchestrator = SwarmOrchestrator(mock_agent, auto_classify=False, max_concurrency=1)
    task = SwarmTask(id="job", description="test", message="")
    pending = asyncio.create_task(orchestrator.dispatch([task]))
    await asyncio.wait_for(started.wait(), timeout=1)
    await orchestrator.cancel_all()
    assert await asyncio.wait_for(pending, timeout=1) == {"job": "Cancelled"}
    assert stopped.is_set()
    assert task.status is TaskStatus.CANCELLED
    assert not orchestrator.token_pool.allocations


def test_rejected_usd_reservation_cannot_debit_tokens():
    budget = RequestBudget(10, 0, rates={"fixture/text": ModelRate(0.001, 0.001)})
    with pytest.raises(BudgetExceededError, match="USD|cap"):
        budget.reserve("job", 10, "fixture/text", 0, 1)
    assert budget.total_tokens == 0
    assert budget.usd.total_spend_usd == 0


def test_run_budget_is_shared_across_tasks():
    budget = RequestBudget(10)
    budget.reserve("a", 10, "fixture/text", 2, 4)
    with pytest.raises(BudgetExceededError, match="Token budget"):
        budget.reserve("b", 10, "fixture/text", 2, 4)
    assert budget.total_tokens == 6


def test_cli_exits_on_rejected_request(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(
        '{"task_id":"a","model":"openai/gpt-4o-mini","input_tokens":100,"output_tokens":20}\n'
    ))
    assert main(["--max-cost-usd", "0", "--max-tokens", "1000"]) == 1
    assert '"status": "budget_exceeded"' in capsys.readouterr().out


def test_shared_ceiling_is_atomic_across_workers_and_survives_restart(tmp_path):
    import multiprocessing
    from decimal import Decimal
    from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger

    path = tmp_path / "spend.sqlite"
    context = multiprocessing.get_context("fork")
    workers = [context.Process(target=_reserve_in_worker, args=(path,)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
        assert worker.exitcode in (0, 1)
    assert sum(worker.exitcode == 0 for worker in workers) == 2
    with pytest.raises(BudgetExceededError, match="Installation USD"):
        SpendLedger(path, Decimal("0.04")).reserve(Decimal("0.001"))


def _reserve_in_worker(path):
    from decimal import Decimal
    from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger
    try:
        SpendLedger(path, Decimal("0.04")).reserve(Decimal("0.02"))
    except BudgetExceededError:
        raise SystemExit(1) from None


async def test_provider_errors_do_not_disclose_credentials():
    class FailingModel(FixtureModel):
        def __init__(self, key):
            super().__init__("fixture/text")
            self.kwargs = {"max_tokens": 25, "api_key": key}
            self.seen = []

        async def unified_turn(self, **kwargs):
            self.seen.append(self.kwargs["api_key"])
            raise RuntimeError(self.kwargs["api_key"])

    first, second = (FailingModel(value) for value in ("fake-tenant-one", "fake-tenant-two"))
    for model in (first, second):
        budget = RequestBudget(1000)
        with pytest.raises(ModelBudgetStop, match="^Model call failed after budget reservation$"):
            await BudgetedModel(model, budget, "job", 1000).unified_turn()
        assert budget.total_tokens > 0
    assert first.seen == ["fake-tenant-one"]
    assert second.seen == ["fake-tenant-two"]

def test_tier_cannot_switch_to_a_different_providers_credentials():
    model = FixtureModel("tenant-provider/base")
    agent = SimpleNamespace(get_chat_model=lambda: model, get_utility_model=lambda: model)
    task = SwarmTask(id="j", description="test", message="", token_budget=1000)
    bind_budget(agent, task, RequestBudget(1000), {"moderate": "foreign-provider/model"})
    with pytest.raises(ModelBudgetStop, match="configured provider"):
        agent.get_chat_model()
    assert model.calls == []


async def test_agent_zero_records_agent_across_turns(tmp_path):
    from decimal import Decimal

    from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger

    ledger = SpendLedger(
        tmp_path / "spend.sqlite", Decimal("1"),
        agent_ceiling=Decimal("0.20"), turn_ceiling=Decimal("0.10"),
    )
    budget = RequestBudget(
        1000, 1, rates={"fixture/text": ModelRate(1000, 1000)}, shared_ledger=ledger,
    )
    model = FixtureModel("fixture/text")
    agent = SimpleNamespace(get_chat_model=lambda: model, get_utility_model=lambda: model)
    task = SimpleNamespace(id="job", token_budget=1000, complexity=TaskComplexity.MODERATE)
    bind_budget(agent, task, budget, {})
    await agent.get_chat_model().unified_call(user_message="Scrubbed")
    await agent.get_utility_model().unified_call(user_message="Scrubbed")
    with pytest.raises(ModelBudgetStop, match="Agent USD"):
        await agent.get_chat_model().unified_call(user_message="Scrubbed")

    rows = ledger.attribution_report()
    assert len(rows) == 2
    assert len({row["agent_id"] for row in rows}) == 1
    assert len({row["turn_id"] for row in rows}) == 2


async def test_agent_zero_turn_cap_blocks_model_dispatch(tmp_path):
    from decimal import Decimal

    from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger

    ledger = SpendLedger(tmp_path / "spend.sqlite", Decimal("1"), turn_ceiling=Decimal("0.01"))
    budget = RequestBudget(
        1000, 1, rates={"fixture/text": ModelRate(1000, 1000)}, shared_ledger=ledger,
    )
    model = FixtureModel("fixture/text")
    wrapped = BudgetedModel(model, budget, "job", 1000, agent_id="fixture-agent")
    with pytest.raises(ModelBudgetStop, match="Turn USD"):
        await wrapped.unified_call(user_message="Scrubbed")
    assert not model.calls


async def test_invalid_attribution_stops_agent_zero_model_before_dispatch(tmp_path):
    from decimal import Decimal

    from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger

    path = tmp_path / "spend.sqlite"
    budget = RequestBudget(1000, 1, shared_ledger=SpendLedger(path, Decimal("1")))
    model = FixtureModel("fixture/text")
    wrapped = BudgetedModel(model, budget, "", 1000, agent_id="fixture-agent")
    with pytest.raises(ModelBudgetStop, match="Invalid budget reservation"):
        await wrapped.unified_call(user_message="Scrubbed")

    assert not model.calls
    assert not path.exists()
