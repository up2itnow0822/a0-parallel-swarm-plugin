"""Apply the portable request budget at Agent Zero's model call boundary."""

import asyncio
import json
from uuid import uuid4

from ...swarmbudget import BudgetExceededError, RequestBudget


class ModelBudgetStop(asyncio.CancelledError):
    """Stop an Agent Zero message loop without its normal exception retry."""


class BudgetedModel:
    def __init__(self, model, budget: RequestBudget, task_id: str, task_limit: int, *, agent_id=None):
        if model is None:
            raise ModelBudgetStop("No model available for the budgeted request")
        self._model = model
        self._budget = budget
        self._task_id = task_id
        self._task_limit = task_limit
        self._agent_id = agent_id

    def __getattr__(self, attr):
        return getattr(self._model, attr)

    async def unified_call(self, **kwargs):
        return await self._run(self._model.unified_call, kwargs)

    async def unified_turn(self, **kwargs):
        return await self._run(self._model.unified_turn, kwargs)

    async def _run(self, invoke, args):
        settings = {**self._model.kwargs, **args}
        if settings.get("a0_api_mode") not in (None, "", "chat", "chat_completions"):
            raise ModelBudgetStop("Budgeted calls require the text chat-completions transport")
        if any(settings.get(key) for key in (
            "tools", "functions", "extra_body", "previous_response_id", "responses_input_items",
            "responses_builtin_tools", "a0_responses_function_tools", "response_format",
        )):
            raise ModelBudgetStop("Cannot reserve tokens for this request shape")

        messages = args.get("messages") or []
        text = [args.get("system_message", ""), args.get("user_message", "")]
        for message in messages:
            if (not isinstance(message.content, str) or getattr(message, "tool_calls", None)
                    or getattr(message, "additional_kwargs", None)):
                raise ModelBudgetStop("Budgeted calls require text-only messages")
            text.append(message.content)

        # Count serialized bytes with framing overhead and reserve the entire
        # output limit before calling the provider.
        prompt = len(json.dumps(text).encode("utf-8")) + 32 * (len(messages) + 1)
        limits = [value for value in (settings.get("max_tokens"), settings.get("max_completion_tokens"))
                  if type(value) is int and value > 0]
        output = min(limits or [1024])
        try:
            ids = {} if self._agent_id is None else {"agent_id": self._agent_id, "turn_id": uuid4().hex}
            self._budget.reserve(self._task_id, self._task_limit, self.model_name, prompt, output, **ids)
        except BudgetExceededError as error:
            raise ModelBudgetStop(str(error)) from error
        except ValueError:
            raise ModelBudgetStop("Invalid budget reservation") from None

        args.update(max_tokens=output, a0_retry_attempts=0, num_retries=0, n=1, explicit_caching=False)
        if settings.get("max_completion_tokens") is not None:
            args["max_completion_tokens"] = output
        try:
            return await invoke(**args)
        except Exception:
            # Provider exceptions may contain request headers or API credentials.
            raise ModelBudgetStop("Model call failed after budget reservation") from None


def bind_budget(agent, task, budget: RequestBudget, tier_models: dict[str, str]):
    """Re-evaluate configured chat tiers before every turn on this subordinate."""
    original = agent.get_chat_model
    utility = agent.get_utility_model
    agent_id = uuid4().hex if budget.shared_ledger is not None else None

    def revise_model(base, key):
        if base is None or not isinstance(key, str) or "/" not in key:
            raise ModelBudgetStop("Tier models require a provider/model identifier")
        if key.split("/", 1)[0] != base.model_name.split("/", 1)[0]:
            raise ModelBudgetStop("Tier models must use the invoking profile's configured provider")
        # Clone the existing scoped wrapper; a fresh provider lookup can bind global credentials.
        if key == base.model_name:
            return base
        copy = getattr(base, "model_copy", None)
        if not callable(copy):
            raise ModelBudgetStop("The configured model cannot be cloned for tier routing")
        try:
            return copy(update={"model_name": key, "kwargs": dict(base.kwargs)})
        except Exception:
            raise ModelBudgetStop("Could not clone the configured model for tier routing") from None

    def chat():
        base = original()
        configured = tier_models.get(task.complexity.value)
        model = revise_model(base, configured) if configured else base
        ledger = budget.usd
        if ledger is not None and model is not None:
            rate = ledger.rates.get(model.model_name)
            if rate is not None:
                tier = ledger.recommend_tier(rate.tier)
                if tier != rate.tier:
                    candidate = tier_models.get(tier, "")
                    cheaper = ledger.rates.get(candidate)
                    if (cheaper is None or cheaper.tier != tier
                            or cheaper.input_per_1m > rate.input_per_1m
                            or cheaper.output_per_1m > rate.output_per_1m):
                        raise ModelBudgetStop(f"No lower-rate {tier} model configured")
                    model = revise_model(base, candidate)
        return BudgetedModel(model, budget, task.id, task.token_budget, agent_id=agent_id)

    def utility_model():
        return BudgetedModel(utility(), budget, task.id, task.token_budget, agent_id=agent_id)

    agent.get_chat_model = chat
    agent.get_utility_model = utility_model
