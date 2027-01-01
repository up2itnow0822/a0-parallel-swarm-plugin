"""Admit a request only when its full reservation fits the run and task budgets."""

from decimal import Decimal
from threading import Lock

from .ledger import Attribution, SpendLedger
from .finops import BudgetExceededError, ModelRate, SwarmBudgetTracker


class RequestBudget:
    def __init__(
        self,
        max_tokens: int,
        max_cost_usd: float | Decimal | None = None,
        rates: dict[str, ModelRate] | None = None,
        shared_ledger: SpendLedger | None = None,
    ):
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        self.max_tokens = max_tokens
        self.usd = None
        if max_cost_usd is not None:
            self.usd = SwarmBudgetTracker(max_cost_usd, max_cost_usd, rates=rates)
        if shared_ledger is not None and self.usd is None:
            raise ValueError("A shared ledger requires a run USD ceiling")
        self.shared_ledger = shared_ledger
        self.total_tokens = 0
        self.task_tokens: dict[str, int] = {}
        self._lock = Lock()

    def reserve(
        self,
        task_id: str,
        task_limit: int,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        agent_id: str | None = None,
        turn_id: str | None = None,
    ) -> None:
        """Debit before dispatch. Retain the reservation if provider usage is unknown."""
        if type(input_tokens) is not int or type(output_tokens) is not int:
            raise ValueError("Token counts must be integers")
        if input_tokens < 0 or output_tokens <= 0:
            raise ValueError("Expected nonnegative input and positive output limits")
        attribution = None
        if agent_id is not None or turn_id is not None:
            if self.shared_ledger is None:
                raise ValueError("Durable attribution requires a shared ledger")
            attribution = Attribution(agent_id, turn_id, task_id, model, input_tokens, output_tokens)
        tokens = input_tokens + output_tokens
        with self._lock:
            next_task = self.task_tokens.get(task_id, 0) + tokens
            if next_task > task_limit or self.total_tokens + tokens > self.max_tokens:
                raise BudgetExceededError("Token budget exhausted")
            if self.usd is not None:
                if model not in self.usd.rates:
                    raise BudgetExceededError("No USD rate configured for the selected model")
                cost = self.usd._cost(model, input_tokens, output_tokens)
                if self.shared_ledger is not None:
                    self.usd.check_reservation(task_id, cost)
                    self.shared_ledger.reserve(cost, attribution)
                self.usd.record_usage(
                    task_id=task_id, agent_role="subordinate", model=model,
                    input_tokens=input_tokens, output_tokens=output_tokens,
                )
            self.task_tokens[task_id] = next_task
            self.total_tokens += tokens
