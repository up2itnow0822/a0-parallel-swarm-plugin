"""SwarmBudget FinOps engine: multi-provider USD spend caps, per-agent attribution, and tier downgrade.

Zero-dependency module designed to pair with TokenPool and ModelRouter so runaway
multi-agent loops halt deterministically before exceeding configured USD budgets.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any


class BudgetExceededError(RuntimeError):
    """Raised when a swarm or per-task USD spend cap would be exceeded."""


@dataclass(frozen=True)
class ModelRate:
    """USD cost per 1,000,000 tokens for a provider model."""

    input_per_1m: float
    output_per_1m: float
    tier: str = "moderate"  # "free" | "simple" | "moderate" | "complex"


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
        total_usd_cap: float = 5.0,
        per_task_usd_cap: float = 1.5,
        warning_threshold_pct: float = 0.8,
        rates: dict[str, ModelRate] | None = None,
        fallback_rate: ModelRate | None = None,
    ):
        if not math.isfinite(total_usd_cap) or total_usd_cap < 0:
            raise ValueError("total_usd_cap must be a finite number >= 0")
        if not math.isfinite(per_task_usd_cap) or per_task_usd_cap < 0:
            raise ValueError("per_task_usd_cap must be a finite number >= 0")
        if not (0.0 < warning_threshold_pct <= 1.0):
            raise ValueError("warning_threshold_pct must be in (0.0, 1.0]")

        self.total_usd_cap = float(total_usd_cap)
        self.per_task_usd_cap = float(per_task_usd_cap)
        self.warning_threshold_pct = float(warning_threshold_pct)
        self.rates = dict(DEFAULT_MODEL_RATES)
        if rates:
            self.rates.update(rates)
        self.fallback_rate = fallback_rate or ModelRate(3.00, 15.00, "moderate")
        self.events: list[SpendEvent] = []
        self._task_spend: dict[str, float] = {}
        self._role_spend: dict[str, float] = {}
        self._total_spend: float = 0.0

    def estimate_cost_usd(self, model: str, input_tokens: int, output_tokens: int) -> float:
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("Token counts must be non-negative")
        rate = self.rates.get(model, self.fallback_rate)
        cost = (input_tokens * rate.input_per_1m + output_tokens * rate.output_per_1m) / 1_000_000.0
        return round(cost, 8)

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
        cost = self.estimate_cost_usd(model, input_tokens, output_tokens)
        next_task = round(self._task_spend.get(task_id, 0.0) + cost, 8)
        next_total = round(self._total_spend + cost, 8)

        if enforce:
            if next_task > self.per_task_usd_cap + 1e-12:
                raise BudgetExceededError(
                    f"Task '{task_id}' spend ${next_task:.4f} exceeds per-task cap ${self.per_task_usd_cap:.4f}"
                )
            if next_total > self.total_usd_cap + 1e-12:
                raise BudgetExceededError(
                    f"Swarm total spend ${next_total:.4f} exceeds total cap ${self.total_usd_cap:.4f}"
                )

        event = SpendEvent(
            task_id=task_id,
            agent_role=agent_role,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )
        self.events.append(event)
        self._task_spend[task_id] = next_task
        self._role_spend[agent_role] = round(self._role_spend.get(agent_role, 0.0) + cost, 8)
        self._total_spend = next_total
        return event

    @property
    def total_spend_usd(self) -> float:
        return self._total_spend

    @property
    def remaining_usd(self) -> float:
        return round(max(0.0, self.total_usd_cap - self._total_spend), 8)

    @property
    def utilization_pct(self) -> float:
        if self.total_usd_cap == 0:
            return 1.0 if self._total_spend > 0 else 0.0
        return min(1.0, self._total_spend / self.total_usd_cap)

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
            "total_spend_usd": round(self._total_spend, 6),
            "total_usd_cap": self.total_usd_cap,
            "remaining_usd": round(self.remaining_usd, 6),
            "utilization_pct": round(util * 100.0, 2),
            "top_roles": sorted(
                [{"role": r, "cost_usd": round(c, 6)} for r, c in self._role_spend.items()],
                key=lambda x: x["cost_usd"],
                reverse=True,
            ),
        }

    def attribution_report(self) -> dict[str, Any]:
        return {
            "total_usd_cap": self.total_usd_cap,
            "per_task_usd_cap": self.per_task_usd_cap,
            "total_spend_usd": round(self._total_spend, 6),
            "remaining_usd": round(self.remaining_usd, 6),
            "utilization_pct": round(self.utilization_pct * 100.0, 2),
            "by_role": {r: round(c, 6) for r, c in sorted(self._role_spend.items())},
            "by_task": {t: round(c, 6) for t, c in sorted(self._task_spend.items())},
            "events_count": len(self.events),
            "alert": self.circuit_breaker_alert(),
        }
