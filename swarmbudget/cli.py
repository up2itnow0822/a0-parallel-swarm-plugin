"""Check a sequence of proposed model requests from a JSON Lines stream."""

import argparse
import json
import sys
from pathlib import Path

from . import BudgetExceededError, ModelRate, RequestBudget


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-cost-usd", type=float, required=True)
    parser.add_argument("--max-tokens", type=int, required=True)
    parser.add_argument("--per-task-tokens", type=int)
    parser.add_argument("--rates", type=Path, help="JSON map of model keys to rate objects")
    args = parser.parse_args(argv)
    count = 0
    try:
        rates = {key: ModelRate(**value) for key, value in json.loads(args.rates.read_text(encoding="utf-8")).items()} if args.rates else None
        budget = RequestBudget(args.max_tokens, args.max_cost_usd, rates=rates)
        task_limit = args.per_task_tokens if args.per_task_tokens is not None else args.max_tokens
        if task_limit <= 0:
            raise ValueError("--per-task-tokens must be positive")
        for count, line in enumerate(sys.stdin, 1):
            event = json.loads(line)
            budget.reserve(event["task_id"], task_limit, event["model"], event["input_tokens"], event["output_tokens"])
    except BudgetExceededError as exc:
        print(json.dumps({"status": "budget_exceeded", "line": count, "reason": str(exc)}))
        return 1
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError) as exc:
        print(f"Invalid input at line {count}: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({
        "status": "accepted", "requests": count, "reserved_tokens": budget.total_tokens,
        "reserved_usd": budget.usd.total_spend_usd,
    }))
    return 0
