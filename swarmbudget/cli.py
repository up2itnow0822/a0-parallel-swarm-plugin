"""Check a sequence of proposed model requests from a JSON Lines stream."""

import argparse
import json
import sys
from decimal import Decimal
from pathlib import Path

from . import BudgetExceededError, ModelRate, RequestBudget
from .ledger import SpendLedger


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-cost-usd", required=True)
    parser.add_argument("--max-tokens", type=int, required=True)
    parser.add_argument("--per-task-tokens", type=int)
    parser.add_argument("--rates", type=Path, help="JSON map of model keys to rate objects")
    parser.add_argument("--ledger", type=Path, help="Absolute SQLite path. Admit one event per invocation.")
    parser.add_argument("--agent-max-cost-usd")
    parser.add_argument("--turn-max-cost-usd")
    parser.add_argument("--attribution", action="store_true", help="Read committed ledger rows with empty stdin")
    args = parser.parse_args(argv)
    if args.ledger is None:
        if args.agent_max_cost_usd is not None or args.turn_max_cost_usd is not None or args.attribution:
            parser.error("Scoped ceilings and attribution require --ledger")
    elif not args.ledger.is_absolute():
        parser.error("--ledger must be an absolute path")
    count = 0
    try:
        rates = {key: ModelRate(**value) for key, value in json.loads(args.rates.read_text(encoding="utf-8")).items()} if args.rates else None
        cap = Decimal(args.max_cost_usd)
        ledger = None
        if args.ledger is not None:
            ledger = SpendLedger(
                args.ledger, cap,
                agent_ceiling=Decimal(args.agent_max_cost_usd) if args.agent_max_cost_usd is not None else None,
                turn_ceiling=Decimal(args.turn_max_cost_usd) if args.turn_max_cost_usd is not None else None,
            )
        budget = RequestBudget(args.max_tokens, cap, rates=rates, shared_ledger=ledger)
        task_limit = args.per_task_tokens if args.per_task_tokens is not None else args.max_tokens
        if task_limit <= 0:
            raise ValueError("--per-task-tokens must be positive")
        lines = sys.stdin
        if ledger is not None:
            line = next(lines, None)
            if args.attribution:
                if line is not None:
                    raise ValueError("--attribution requires empty stdin")
            elif line is None or next(lines, None) is not None:
                raise ValueError("--ledger requires exactly one request")
            lines = () if line is None else (line,)
        for count, line in enumerate(lines, 1):
            event = json.loads(line)
            ids = {} if ledger is None else {"agent_id": event["agent_id"], "turn_id": event["turn_id"]}
            if ledger is not None and not all(isinstance(value, str) and value.strip() for value in ids.values()):
                raise ValueError("Expected nonempty agent_id and turn_id")
            budget.reserve(
                event["task_id"], task_limit, event["model"], event["input_tokens"], event["output_tokens"], **ids,
            )
        if count == 0 and not args.attribution:
            raise ValueError("Expected at least one request")
        attribution = {"attribution": ledger.attribution_report()} if args.attribution else {}
    except BudgetExceededError as exc:
        print(json.dumps({"status": "budget_exceeded", "line": count, "reason": str(exc)}))
        return 1
    except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        print(f"Invalid input at line {count}: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({
        "status": "accepted", "requests": count, "reserved_tokens": budget.total_tokens,
        "reserved_usd": budget.usd.total_spend_usd, **attribution,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
