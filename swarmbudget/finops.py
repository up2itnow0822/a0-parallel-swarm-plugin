"""SwarmBudget FinOps engine: multi-provider USD spend caps, per-agent attribution, and tier downgrade.

Zero-dependency module designed to pair with TokenPool and ModelRouter so runaway
multi-agent loops halt deterministically before exceeding configured USD budgets.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any


class BudgetExceededError(RuntimeError):
    """Raised when a swarm or per-task USD spend cap would be exceeded."""


@dataclass(frozen=True)
class ModelRate:
    """USD cost per 1,000,000 tokens for a provider model."""

    input_per_1m: float
    output_per_1m: float
    tier: str = "moderate"

    def __post_init__(self):
        if any(not math.isfinite(rate) or rate < 0 for rate in (self.input_per_1m, self.output_per_1m)):
            raise ValueError("Model rates must be finite and nonnegative")
        if self.tier not in {"free", "simple", "moderate", "complex"}:
            raise ValueError(f"Unknown model tier: {self.tier}")
        if self.tier == "free" and (self.input_per_1m or self.output_per_1m):
            raise ValueError("A free model must have zero input and output rates")


DEFAULT_MODEL_RATES: dict[str, ModelRate] = {
    "ollama/llama3.2:3b": ModelRate(0.0, 0.0, "free"),
    "opencode/deepseek-v4.1-flash-free": ModelRate(0.0, 0.0, "free"),
    "openai/gpt-4o-mini": ModelRate(0.15, 0.60, "simple"),
    "openai/gpt-5.4-mini": ModelRate(0.25, 1.00, "simple"),
    "anthropic/claude-haiku-4-5": ModelRate(0.80, 4.00, "simple"),
    "xai/grok-3-mini": ModelRate(0.30, 0.50, "simple"),
    "openai/gpt-4o": ModelRate(2.50, 10.00, "moderate"),
    "anthropic/claude-sonnet-4-5": ModelRate(3.00, 15.00, "moderate"),
    "xai/grok-4": ModelRate(3.00, 15.00, "complex"),
    "openai/gpt-5.6-sol": ModelRate(5.00, 15.00, "complex"),
    "anthropic/claude-opus-4-1": ModelRate(15.00, 75.00, "complex"),
}


@dataclass
class SpendEvent:
    task_id: str
    agent_role: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    timestamp: float = field(default_factory=time.time)


class SwarmBudgetTracker:
    """Tracks multi-provider USD spend with hard caps and automatic tier downgrade."""

    def __init__(
        self,
        total_usd_cap: float | Decimal = 5.0,
        per_task_usd_cap: float | Decimal = 1.5,
        warning_threshold_pct: float = 0.8,
        rates: dict[str, ModelRate] | None = None,
    ):
        if not math.isfinite(total_usd_cap) or total_usd_cap < 0:
            raise ValueError("total_usd_cap must be a finite number >= 0")
        if not math.isfinite(per_task_usd_cap) or per_task_usd_cap < 0:
            raise ValueError("per_task_usd_cap must be a finite number >= 0")
        if not (0.0 < warning_threshold_pct <= 1.0):
            raise ValueError("warning_threshold_pct must be in (0.0, 1.0]")

        self._total_cap = Decimal(str(total_usd_cap))
        self._task_cap = Decimal(str(per_task_usd_cap))
        self.total_usd_cap = float(total_usd_cap)
        self.per_task_usd_cap = float(per_task_usd_cap)
        self.warning_threshold_pct = float(warning_threshold_pct)
        self.rates = dict(DEFAULT_MODEL_RATES)
        if rates:
            self.rates.update(rates)
        self.events: list[SpendEvent] = []
        self._task_spend: dict[str, Decimal] = {}
        self._role_spend: dict[str, Decimal] = {}
        self._total_spend = Decimal(0)

    def estimate_cost_usd(self, model: str, input_tokens: int, output_tokens: int) -> float:
        return float(self._cost(model, input_tokens, output_tokens))

    def _cost(self, model: str, input_tokens: int, output_tokens: int) -> Decimal:
        if type(input_tokens) is not int or type(output_tokens) is not int:
            raise ValueError("Token counts must be integers")
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("Token counts must be nonnegative")
        if model not in self.rates:
            raise BudgetExceededError("No USD rate configured for the selected model")
        rate = self.rates[model]
        return (
            input_tokens * Decimal(str(rate.input_per_1m))
            + output_tokens * Decimal(str(rate.output_per_1m))
        ) / 1_000_000

    def check_reservation(self, task_id: str, cost: Decimal) -> None:
        if self._task_spend.get(task_id, Decimal(0)) + cost > self._task_cap:
            raise BudgetExceededError("per-task cap exceeded")
        if self._total_spend + cost > self._total_cap:
            raise BudgetExceededError("total cap exceeded")

    def record_usage(
        self,
        *,
        task_id: str,
        agent_role: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        enforce: bool = True,
    ) -> SpendEvent:
        cost = self._cost(model, input_tokens, output_tokens)
        next_task = self._task_spend.get(task_id, Decimal(0)) + cost
        next_total = self._total_spend + cost

        if enforce:
            self.check_reservation(task_id, cost)

        event = SpendEvent(
            task_id=task_id,
            agent_role=agent_role,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=float(cost),
        )
        self.events.append(event)
        self._task_spend[task_id] = next_task
        self._role_spend[agent_role] = self._role_spend.get(agent_role, Decimal(0)) + cost
        self._total_spend = next_total
        return event

    @property
    def total_spend_usd(self) -> float:
        return float(self._total_spend)

    @property
    def remaining_usd(self) -> float:
        return round(max(0.0, self.total_usd_cap - self.total_spend_usd), 8)

    @property
    def utilization_pct(self) -> float:
        if self.total_usd_cap == 0:
            return 1.0 if self._total_spend > 0 else 0.0
        return min(1.0, self.total_spend_usd / self.total_usd_cap)

    def recommend_tier(self, requested_tier: str) -> str:
        """Downgrade model tier automatically as spend nears the hard USD cap."""
        order = ["free", "simple", "moderate", "complex"]
        if requested_tier not in order:
            requested_tier = "moderate"
        if self.total_usd_cap == 0:
            return "free"
        util = self.utilization_pct
        if util >= 0.95:
            return "free"
        if util >= self.warning_threshold_pct:
            idx = order.index(requested_tier)
            return order[max(0, idx - 1)]
        return requested_tier

    def circuit_breaker_alert(self) -> dict[str, Any] | None:
        """Return a Slack/webhook-ready payload once warning threshold is crossed."""
        util = self.utilization_pct
        if util < self.warning_threshold_pct:
            return None
        severity = "critical" if util >= 0.95 else "warning"
        return {
            "event": "swarmbudget.threshold_reached",
            "severity": severity,
            "total_spend_usd": round(self.total_spend_usd, 6),
            "total_usd_cap": self.total_usd_cap,
            "remaining_usd": round(self.remaining_usd, 6),
            "utilization_pct": round(util * 100.0, 2),
            "top_roles": sorted(
                [{"role": r, "cost_usd": round(float(c), 6)} for r, c in self._role_spend.items()],
                key=lambda x: x["cost_usd"],
                reverse=True,
            ),
        }

    def attribution_report(self) -> dict[str, Any]:
        return {
            "total_usd_cap": self.total_usd_cap,
            "per_task_usd_cap": self.per_task_usd_cap,
            "total_spend_usd": round(self.total_spend_usd, 6),
            "remaining_usd": round(self.remaining_usd, 6),
            "utilization_pct": round(self.utilization_pct * 100.0, 2),
            "by_role": {r: round(float(c), 6) for r, c in sorted(self._role_spend.items())},
            "by_task": {t: round(float(c), 6) for t, c in sorted(self._task_spend.items())},
            "events_count": len(self.events),
            "alert": self.circuit_breaker_alert(),
        }
