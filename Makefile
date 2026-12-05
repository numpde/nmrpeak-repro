REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PYTHON ?= python3

include make/bootstrap/acquisition/tools/provider.mk

.DEFAULT_GOAL := help
.PHONY: help check/source weights/check benchmark benchmark/devices benchmark/verify
.PHONY: test/scientific-service
.PHONY: release/write release/check release/install
.PHONY: checkpoint/import checkpoint/recover upstream-contracts/check upstream-contracts/write

export NMRPEAK_BENCHMARK_MODELS := $(MODELS)
export NMRPEAK_BENCHMARK_DEVICES := $(DEVICES)
export NMRPEAK_BENCHMARK_CASES := $(CASES)
export NMRPEAK_BENCHMARK_THREADS := $(THREADS)
export NMRPEAK_BENCHMARK_WARMUPS := $(WARMUPS)
export NMRPEAK_BENCHMARK_REPETITIONS := $(REPETITIONS)
export NMRPEAK_BENCHMARK_TIMEOUT := $(TIMEOUT)

help:
	@printf '%s\n' \
		'NMRPeak provider' \
		'' \
		'Shared package, build, test, deployment, retirement and cleanup commands are provided by provider.mk.' \
		'  make packages/prepare|lock|stage|apply|acquire|check PROFILE=<target> WHEELHOUSE=<path> DOCKER_CONTEXT=<name>' \
		'  make build PROFILE=<provider|hf-runner|chf-runner|test-runner|benchmark> WHEELHOUSE=<path> DOCKER_CONTEXT=<name>' \
		'  make test PROFILE=<target> TEST_SUITE=<service> DOCKER_CONTEXT=<name>' \
		'  make up|down|config|status|logs DEPLOYMENT=<localhost|nmr-dapp32-com> DOCKER_CONTEXT=<name>' \
		'' \
		'Domain checks and archive operations:' \
		'  make check/source' \
		'  make weights/check' \
		'  make benchmark [DEVICES=cpu|all|<GPU-UUID>...] [MODELS=hf chf]' \
		'  make benchmark/devices' \
		'  make benchmark/verify RUN=<completed-run>' \
		'  make release/write|check|install RUNNER=<nmrpeak_hf_v1|nmrpeak_chf_v1> RELEASE=<name> ARCHIVE=<path>' \
		'  make checkpoint/import RUNNER=<nmrpeak_hf_v1|nmrpeak_chf_v1> RELEASE=<name> ARCHIVE=<path> DOCKER_CONTEXT=<name>' \
		'  make checkpoint/recover VOLUME=<name> CONFIRM=<same-name> DOCKER_CONTEXT=<name>'

check/source:
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmrpeak_source "$(REPOSITORY_ROOT)"

weights/check:
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmrpeak_weights check "$(REPOSITORY_ROOT)"

benchmark/devices:
	@$(PYTHON) -m benchmark_tools.host devices

benchmark:
	@bash "$(REPOSITORY_ROOT)/scripts/benchmark.sh"

benchmark/verify:
	@test -n '$(RUN)' || { printf '%s\n' 'Set RUN to one retained benchmark run.' >&2; exit 2; }
	@$(PYTHON) -m benchmark_tools.archive '$(RUN)'

release/write release/check release/install:
	@test -n '$(RUNNER)' -a -n '$(RELEASE)' -a -n '$(ARCHIVE)' || {
		printf '%s\n' 'Set RUNNER, RELEASE and ARCHIVE.' >&2; exit 2; }
	@operation='$(@F)'; declaration='$(DECLARATION)'; \
	case "$$operation" in check|install) test -n "$$declaration" || { printf '%s\n' 'Set DECLARATION for check or install.' >&2; exit 2; };; esac; \
	case '$(RUNNER)' in nmrpeak_hf_v1) module=repository_checks.hf_release;; nmrpeak_chf_v1) module=repository_checks.chf_release;; *) exit 2;; esac; \
	args=("$$operation" --runner '$(RUNNER)' --release '$(RELEASE)' --archive '$(ARCHIVE)'); \
	if [[ -n "$$declaration" ]]; then args+=(--declaration "$$declaration"); fi; \
	PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" $(PYTHON) -m "$$module" "$${args[@]}"

checkpoint/import:
	@test -n '$(RUNNER)' -a -n '$(RELEASE)' -a -n '$(ARCHIVE)' || {
		printf '%s\n' 'Set RUNNER, RELEASE and ARCHIVE.' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/operator.sh" "$(REPOSITORY_ROOT)"; \
		source "$(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/docker_context.sh"; select_docker_context; \
		case '$(RUNNER)' in nmrpeak_hf_v1) module=repository_checks.hf_checkpoint;; nmrpeak_chf_v1) module=repository_checks.chf_checkpoint;; *) exit 2;; esac; \
		NMR_SELECTED_DOCKER_ENDPOINT="$$NMR_SELECTED_DOCKER_ENDPOINT" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m "$$module" import --runner '$(RUNNER)' --release '$(RELEASE)' --archive '$(ARCHIVE)'

checkpoint/recover:
	@test -n '$(VOLUME)' -a '$(VOLUME)' = '$(CONFIRM)' || {
		printf '%s\n' 'Set VOLUME and matching CONFIRM.' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/operator.sh" "$(REPOSITORY_ROOT)"; \
		source "$(REPOSITORY_ROOT)/make/bootstrap/acquisition/tools/docker_context.sh"; select_docker_context; \
		case '$(VOLUME)' in nmrpeak-hf-checkpoint-*) module=repository_checks.hf_checkpoint;; nmrpeak-chf-checkpoint-*) module=repository_checks.chf_checkpoint;; *) exit 2;; esac; \
		NMR_SELECTED_DOCKER_ENDPOINT="$$NMR_SELECTED_DOCKER_ENDPOINT" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m "$$module" recover --volume '$(VOLUME)' --confirm '$(CONFIRM)'

upstream-contracts/check upstream-contracts/write:
	@test -n '$(NMR_API_V1_DIR)' -a -n '$(RELEASE)' || {
		printf '%s\n' 'Set NMR_API_V1_DIR and RELEASE.' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmr_api_projection '$(@F)' \
		"$(REPOSITORY_ROOT)" '$(NMR_API_V1_DIR)' '$(RELEASE)'
