# Changelog

## [1.2.0] - Unreleased

- Reserve independently against per-agent, per-turn, and total USD ceilings.
- Keep agent, turn, task, model, and token attribution in the local SQLite ledger across restarts.
- Require a private ledger directory and validate database and sidecar ownership, modes, and file types.
- Use the standalone JSONL command as a pre-dispatch guard in an external harness.

## [1.1.1] - Unreleased

### Added
- Package SwarmBudget as a standalone Python library and JSONL CLI with decimal cost accounting. The CLI checks a stream of proposed requests and returns aggregate reservations for that invocation.
- Enforce run and task token limits and reserve estimated USD before supported Agent Zero subordinate model calls. Use the lowest configured request, profile, and installation cap, with a shared SQLite ledger for the installation-wide total.
- Track reservations by task ID, subordinate role, and model in memory during an Agent Zero run.
- Add a runaway-loop benchmark and regression tests for spend limits, accounting, and concurrent swarm execution.

### Release alignment
- This entry covers the SwarmBudget implementation merged in PR #9 at `5d1bea0`. The existing `v1.1.0` release points to `38381fb`, which precedes that implementation on a separate branch.
- Aligned the Python package, plugin manifest, and README wheel example at `1.1.1`.
- Keep independent per-agent and per-turn USD ceilings, persistent sub-agent attribution, and external harness adapters out of the `1.1.1` release scope.

## [1.0.1] - 2026-04-03

### Added
- **Integration test suite** — 89 tests across 6 test files covering all modules
  - `test_swarm_orchestrator.py` — dispatch, DAG dependency resolution, cancellation, priority sorting
  - `test_token_pool.py` — budget allocation, exhaustion, per-task limits, usage reports
  - `test_concurrency.py` — semaphore blocking, bounded concurrency, adaptive throttle
  - `test_swarm_memory.py` — store/retrieve, tag/keyword queries, federation, concurrent writes
  - `test_model_router.py` — heuristic + LLM classification, model selection by complexity
  - `test_call_swarm_tool.py` — tool execution with mocked Agent Zero runtime
- `tests/conftest.py` — A0 runtime stubs (Agent, Tool, Response, DirtyJson) for standalone testing
- `pytest.ini` and `requirements-dev.txt`
- **Multi-agent example** in README — "Research 5 Markets Simultaneously" with full JSON task array, dependency chain, and expected output format

### Verified
- Agent Zero compatibility check (latest commit, 2026-04): `Tool`, `Response`, `DirtyJson`, `Agent` interfaces all compatible
- `DATA_NAME_SWARM_ORCHESTRATOR` is plugin-defined (not in A0 core) — uses string constant, no conflict

## [1.0.0] - 2026-03-23

### Added
- Initial release
- Parallel Swarm plugin for Agent Zero — run multiple agents concurrently
- Fan-out task execution with bounded concurrency (up to 20 parallel agents)
- Task dependency graphs (DAG support)
- Token budget management with per-task and total caps
- Smart model routing (cheap models for simple tasks, powerful models for complex ones)
- Shared memory for mid-execution agent communication via `swarm_share`
