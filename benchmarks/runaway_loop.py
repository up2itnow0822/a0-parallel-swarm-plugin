"""Compare simulated request counts with and without admission control for 60 seconds."""

import argparse
import json
import time

from swarmbudget import BudgetExceededError, ModelRate, RequestBudget


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=60.0)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("--seconds must be positive")

    model = "fixture/text-model"
    budget = RequestBudget(100_000, 0.006, rates={model: ModelRate(1.0, 2.0)})
    start = time.monotonic()
    baseline = guarded = 0
    halted_at = None
    while time.monotonic() - start < args.seconds:
        baseline += 1
        if halted_at is None:
            try:
                budget.reserve("runaway", 100_000, model, 1000, 500)
                guarded += 1
            except BudgetExceededError:
                halted_at = time.monotonic() - start
        time.sleep(0.05)
    print(json.dumps({
        "elapsed_seconds": round(time.monotonic() - start, 3),
        "baseline_requests": baseline,
        "guarded_requests": guarded,
        "halt_seconds": None if halted_at is None else round(halted_at, 3),
        "reserved_usd": budget.usd.total_spend_usd,
        "provider_requests": 0,
    }))
    return int(halted_at is None or guarded != 3 or guarded >= baseline)


if __name__ == "__main__":
    raise SystemExit(main())
