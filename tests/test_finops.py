import pytest

from plugins.parallel_swarm.python.helpers.finops import BudgetExceededError, ModelRate, SwarmBudgetTracker


def test_cost_estimation_and_per_role_attribution():
    tracker = SwarmBudgetTracker(total_usd_cap=2.0, per_task_usd_cap=1.0)
    ev1 = tracker.record_usage(
        task_id="t1",
        agent_role="researcher",
        model="openai/gpt-4o-mini",
        input_tokens=100_000,
        output_tokens=50_000,
    )
    assert ev1.cost_usd == pytest.approx(0.045, abs=1e-6)

    ev2 = tracker.record_usage(
        task_id="t2",
        agent_role="builder",
        model="ollama/llama3.2:3b",
        input_tokens=500_000,
        output_tokens=100_000,
    )
    assert ev2.cost_usd == 0.0

    report = tracker.attribution_report()
    assert report["total_spend_usd"] == pytest.approx(0.045, abs=1e-6)
    assert report["by_role"]["researcher"] == pytest.approx(0.045, abs=1e-6)
    assert report["by_role"]["builder"] == 0.0
    assert report["alert"] is None


def test_hard_per_task_and_total_usd_circuit_breakers():
    tracker = SwarmBudgetTracker(total_usd_cap=0.50, per_task_usd_cap=0.20)
    with pytest.raises(BudgetExceededError, match="per-task cap"):
        tracker.record_usage(
            task_id="runaway",
            agent_role="coder",
            model="anthropic/claude-opus-4-1",
            input_tokens=20_000,
            output_tokens=10_000,
        )
    assert tracker.total_spend_usd == 0.0

    tracker.record_usage(
        task_id="t1",
        agent_role="coder",
        model="openai/gpt-4o",
        input_tokens=40_000,
        output_tokens=8_000,
    )
    tracker.record_usage(
        task_id="t2",
        agent_role="coder",
        model="openai/gpt-4o",
        input_tokens=40_000,
        output_tokens=8_000,
    )
    with pytest.raises(BudgetExceededError, match="total cap"):
        tracker.record_usage(
            task_id="t3",
            agent_role="coder",
            model="openai/gpt-4o",
            input_tokens=40_000,
            output_tokens=8_000,
        )


def test_auto_tier_downgrade_and_circuit_breaker_alert():
    tracker = SwarmBudgetTracker(
        total_usd_cap=1.00,
        per_task_usd_cap=1.00,
        warning_threshold_pct=0.80,
        rates={"custom/pro": ModelRate(10.0, 10.0, "complex")},
    )
    assert tracker.recommend_tier("complex") == "complex"

    tracker.record_usage(
        task_id="t1",
        agent_role="analyst",
        model="custom/pro",
        input_tokens=40_000,
        output_tokens=42_000,
    )
    assert tracker.recommend_tier("complex") == "moderate"
    alert = tracker.circuit_breaker_alert()
    assert alert is not None
    assert alert["severity"] == "warning"
    assert alert["top_roles"][0]["role"] == "analyst"

    tracker.record_usage(
        task_id="t2",
        agent_role="analyst",
        model="custom/pro",
        input_tokens=10_000,
        output_tokens=4_000,
    )
    assert tracker.recommend_tier("complex") == "free"
    assert tracker.circuit_breaker_alert()["severity"] == "critical"


def test_zero_usd_cap_enforces_free_only():
    tracker = SwarmBudgetTracker(total_usd_cap=0.0, per_task_usd_cap=0.0)
    assert tracker.recommend_tier("complex") == "free"
    tracker.record_usage(
        task_id="free-task",
        agent_role="scout",
        model="ollama/llama3.2:3b",
        input_tokens=10_000,
        output_tokens=5_000,
    )
    with pytest.raises(BudgetExceededError):
        tracker.record_usage(
            task_id="paid-task",
            agent_role="scout",
            model="openai/gpt-4o-mini",
            input_tokens=1_000,
            output_tokens=1_000,
        )
