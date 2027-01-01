from decimal import Decimal, InvalidOperation
import math
import os
from pathlib import Path

from helpers.tool import Tool, Response
from usr.plugins.parallel_swarm.python.helpers.swarm import SwarmOrchestrator, SwarmTask, TaskStatus
from usr.plugins.parallel_swarm.python.helpers.model_router import TaskComplexity
from usr.plugins.parallel_swarm.swarmbudget import ModelRate
from helpers import dirty_json, plugins
from usr.plugins.parallel_swarm.swarmbudget.ledger import SpendLedger


class SwarmDelegation(Tool):
    """Dispatch multiple tasks to subordinate agents in parallel."""

    async def execute(self, tasks="", max_concurrency=0, token_budget=0, max_cost_usd=None, **kwargs):
        config = self.agent.config
        # Nested swarms would create a second independent budget ledger.
        if self.agent.get_data("_swarm_task_id"):
            return Response(message="Nested swarm dispatch is disabled for budgeted tasks.", break_loop=False)

        if not getattr(config, "swarm_enabled", True):
            return Response(
                message="Swarm mode is disabled in settings.",
                break_loop=False,
            )

        # Parse tasks from JSON string
        task_list = dirty_json.DirtyJson.parse_string(str(tasks))
        if not task_list or not isinstance(task_list, list):
            return Response(
                message="Error: 'tasks' must be a JSON array of task objects. "
                "Each object needs at least 'description' and 'message' fields.",
                break_loop=False,
            )

        # Build SwarmTask objects
        swarm_tasks = []
        for i, t in enumerate(task_list):
            if not isinstance(t, dict):
                continue

            # Parse complexity if provided. Track whether the caller provided
            # an explicit value so _classify_tasks knows what to reclassify.
            complexity = TaskComplexity.MODERATE
            complexity_str = str(t.get("complexity", "")).lower()
            explicit_complexity = complexity_str in ("simple", "moderate", "complex")
            if complexity_str == "simple":
                complexity = TaskComplexity.SIMPLE
            elif complexity_str == "complex":
                complexity = TaskComplexity.COMPLEX
            elif complexity_str == "moderate":
                complexity = TaskComplexity.MODERATE

            task = SwarmTask(
                id=str(t.get("id", f"task_{i}")),
                description=t.get("description", f"Task {i}"),
                message=t.get("message", t.get("description", "")),
                complexity=complexity,
                profile=getattr(config, "profile", ""),
                priority=int(t.get("priority", 0)),
                dependencies=t.get("depends_on", []) or [],
                token_budget=int(t.get("token_budget", 0)),
                _auto_classified=not explicit_complexity,
            )
            swarm_tasks.append(task)

        if not swarm_tasks:
            return Response(
                message="Error: No valid tasks found in the provided list.",
                break_loop=False,
            )

        settings = plugins.get_plugin_config("parallel_swarm", agent=self.agent) or {}
        try:
            def parse_cap(value):
                if value is None or value == "":
                    return None
                cap = Decimal(str(value))
                if not cap.is_finite() or cap < 0 or not math.isfinite(float(cap)):
                    raise ValueError("invalid USD ceiling")
                return cap

            installation_cap = parse_cap(os.environ.get("SWARMBUDGET_OWNER_MAX_USD"))
            profile_cap = parse_cap(settings.get("max_cost_usd"))
            agent_cap = parse_cap(settings.get("agent_max_cost_usd"))
            turn_cap = parse_cap(settings.get("turn_max_cost_usd"))
            if installation_cap is None and (agent_cap is not None or turn_cap is not None):
                raise ValueError("Scoped ceilings require the installation ledger")
            request_cap = parse_cap(max_cost_usd)
            ceilings = [cap for cap in (installation_cap, profile_cap, request_cap) if cap is not None]
            usd_limit = float(min(ceilings)) if ceilings else None
            shared_ledger = None
            if installation_cap is not None:
                default_path = Path.home() / ".local" / "state" / "swarmbudget" / "spend.sqlite3"
                path = Path(os.environ.get("SWARMBUDGET_LEDGER_PATH", str(default_path)))
                if not path.is_absolute():
                    raise ValueError("ledger path must be absolute")
                shared_ledger = SpendLedger(
                    path, installation_cap, agent_ceiling=agent_cap, turn_ceiling=turn_cap,
                )
            rates = {
                key: ModelRate(**rate)
                for key, rate in (settings.get("model_rates") or getattr(config, "swarm_model_rates", None) or {}).items()
            }
        except (AttributeError, InvalidOperation, OverflowError, TypeError, ValueError):
            return Response(message="Invalid swarm budget configuration", break_loop=False)

        # Create orchestrator
        owner_concurrency = int(settings.get("max_concurrency", getattr(config, "swarm_max_concurrency", 5)))
        owner_tokens = int(settings.get("token_budget", getattr(config, "swarm_token_budget", 100000)))
        owner_task_tokens = int(settings.get("per_task_budget", getattr(config, "swarm_per_task_budget", 20000)))
        concurrency = min(int(max_concurrency or owner_concurrency), owner_concurrency)
        budget = min(int(token_budget or owner_tokens), owner_tokens)
        if min(concurrency, budget, owner_task_tokens) <= 0 or any(task.token_budget < 0 for task in swarm_tasks):
            return Response(message="Invalid swarm token or concurrency limit", break_loop=False)
        for task in swarm_tasks:
            task.token_budget = min(task.token_budget or owner_task_tokens, owner_task_tokens, budget)
        orchestrator = SwarmOrchestrator(
            parent_agent=self.agent,
            max_concurrency=concurrency,
            token_budget=budget,
            per_task_budget=min(owner_task_tokens, budget),
            auto_classify=settings.get("auto_classify", getattr(config, "swarm_auto_classify", True)),
            max_cost_usd=usd_limit,
            model_rates=rates,
            shared_ledger=shared_ledger,
            tier_models={
                tier: settings.get(f"{tier}_model") or getattr(config, f"swarm_model_{tier}", "")
                for tier in ("free", "simple", "moderate", "complex")
            },
        )

        # Store reference on agent
        self.agent.set_data("_swarm_orchestrator", orchestrator)

        # Dispatch and collect results
        results = await orchestrator.dispatch(swarm_tasks)

        # Format combined response
        formatted = orchestrator.format_results(results)

        # Summary line
        completed = sum(1 for t in orchestrator.tasks.values() if t.status == TaskStatus.COMPLETED)
        failed = sum(1 for t in orchestrator.tasks.values() if t.status == TaskStatus.FAILED)
        total = len(orchestrator.tasks)
        summary = f"\n\n---\n**Swarm Summary:** {completed}/{total} tasks completed"
        if failed:
            summary += f", {failed} failed"
        summary += f" | Tokens reserved: {orchestrator.request_budget.total_tokens}"
        if orchestrator.request_budget.usd is not None:
            summary += f" | Estimated USD reserved: ${orchestrator.request_budget.usd.total_spend_usd:.6f}"

        return Response(
            message=formatted + summary,
            break_loop=False,
        )

    def get_log_object(self):
        return self.agent.context.log.log(
            type="subagent",
            heading=f"icon://hub {self.agent.agent_name}: Dispatching Swarm Tasks",
            content="",
            kvps={},
        )
