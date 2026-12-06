# Sample sizes are knobs: `make tau2 N=40 K=4` scales the frozen test subset (N <= 40) and the trials.
N ?= 10
K ?= 2
BACKEND ?= anthropic
SCEN_N ?= 10
VERSION ?= v3

# Round 4 (docs/PREREG_round4.md): claude -p only, at most 2 simulations at a time.
R4 = SE_MAX_CLAUDE_PROCS=2 uv run python -m support_evals.bench.run --backend claude_cli --workers 1

.PHONY: trace-demo round4-e1 round4-e3 integrity init check lint types test widget gate tau2 dev ablations scenarios flywheel regress dashboard screenshots reproduce

init:
	./scripts/fetch_tau2.sh
	uv sync --all-extras
	cd web/widget && npm ci --silent

lint:
	uv run ruff check src tests scripts

types:
	uv run mypy

test:
	SE_LLM_BACKEND=replay uv run pytest -q

widget:
	cd web/widget && npm run --silent check

gate:
	SE_LLM_BACKEND=replay uv run python -m support_evals.flywheel.regress gate --version $(VERSION)

# Committed results must recompute from the committed raw runs, and tau2 must be unmodified.
integrity:
	uv run python scripts/check_tau2_pristine.py > /dev/null
	for a in tau2_test ablations scenarios taxonomy judge; do uv run python scripts/check_results.py $$a > /dev/null || exit 1; done

# Offline: replay backend only, zero live LLM calls.
check: lint types test widget gate integrity

# ---- live paths (LLM calls; outputs land in results/) ----
tau2:
	SE_API_NO_FALLBACK=1 SE_BUDGET_CAP_USD=4.40 uv run python -m support_evals.bench.run --agent llm_agent --split test --n $(N) --trials $(K) --backend $(BACKEND) --run-id llm_agent_test$(N)_api
	SE_API_NO_FALLBACK=1 SE_BUDGET_CAP_USD=4.40 uv run python -m support_evals.bench.run --agent policy_agent --split test --n $(N) --trials $(K) --backend $(BACKEND) --run-id policy_agent_test$(N)_api
	uv run python -m support_evals.report tau2

dev:
	uv run python -m support_evals.bench.run --agent llm_agent --split dev --n $(N) --run-id llm_agent_dev$(N)
	uv run python -m support_evals.bench.run --agent policy_agent --split dev --n $(N) --run-id policy_agent_dev$(N)

ablations:
	for a in planner arg_check confirm_gate identity_gate handoff; do \
	  uv run python -m support_evals.bench.run --agent policy_agent__minus_$$a --split dev --n 10 --run-id policy_agent__minus_$${a}_dev10; done
	uv run python -m support_evals.report ablations

scenarios:
	for v in baseline v1 v2 v3; do \
	  SE_LLM_BACKEND=claude_cli uv run python -m support_evals.scenarios --version $$v --split all --n $(SCEN_N) --run-id scen_$${v}_20; \
	  SE_LLM_BACKEND=claude_cli uv run python -m support_evals.report judge scen_$${v}_20; done
	uv run python -m support_evals.report scenarios

flywheel:
	SE_LLM_BACKEND=claude_cli uv run python -m support_evals.flywheel.label --tau2-runs llm_agent_dev10,policy_agent_dev10 --scenario-runs scen_baseline_20,scen_v1_20
	uv run python -m support_evals.flywheel.cluster
	uv run python -m support_evals.flywheel.regress generate

regress:
	for v in v1 v2 v3 broken; do SE_LLM_BACKEND=claude_cli uv run python -m support_evals.flywheel.regress run --version $$v; done

trace-demo:
	uv run python scripts/trace_demo.py

dashboard:
	uv run python -m support_evals.dashboard.build

screenshots: dashboard
	uv run python scripts/screenshots.py

reproduce: tau2 dev scenarios flywheel regress dashboard

round4-e1:
	uv run python scripts/check_freeze.py
	$(R4) --agent llm_agent --split devplus --trials 1 --trial-offset 2 --run-id llm_agent_devplus_t2 & pid=$$!; \
	$(R4) --agent llm_agent --split devplus --trials 2 --model claude-sonnet-5-5 --run-id e1_sonnet_devplus_k2; \
	s=$$?; wait $$pid && [ $$s -eq 0 ]  # either worker failing fails the target
	uv run python -m support_evals.report round4

round4-e3:
	uv run python scripts/check_freeze.py
	$(R4) --agent llm_agent --split fresh34 --trials 4 --run-id e3_llm_agent_fresh34_k4 & pid=$$!; \
	$(R4) --agent guarded_llm_agent --split fresh34 --trials 4 --run-id e3_guarded_fresh34_k4; \
	s=$$?; wait $$pid && [ $$s -eq 0 ]  # either worker failing fails the target
	uv run python -m support_evals.report round4
