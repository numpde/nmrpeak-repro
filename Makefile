REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PYTHON ?= python3

include make/bootstrap/acquisition/tools/provider.mk

override export REPRO_EXPLICIT_INPUTS := $(strip $(REPRO_EXPLICIT_INPUTS) $(foreach name,RUNNER RELEASE ARCHIVE DECLARATION VOLUME CONFIRM CAMPAIGN BASELINE,$(if $(filter command line,$(origin $(name))),$(name))))
override export REPRO_RUNNER := $(value RUNNER)
override export REPRO_RELEASE := $(value RELEASE)
override export REPRO_ARCHIVE := $(value ARCHIVE)
override export REPRO_DECLARATION := $(value DECLARATION)
override export REPRO_VOLUME := $(value VOLUME)
override export REPRO_CONFIRM := $(value CONFIRM)
override export REPRO_CAMPAIGN := $(value CAMPAIGN)
override export REPRO_BASELINE := $(value BASELINE)
unexport RUNNER RELEASE ARCHIVE DECLARATION VOLUME CONFIRM CAMPAIGN BASELINE

.DEFAULT_GOAL := help
.PHONY: help check/source weights/check weights/download benchmark benchmark/devices benchmark/verify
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
		'  make weights/check|download NETWORK_INTERFACE=<interface>' \
		'  make test/scientific-service CAMPAIGN=normal DOCKER_CONTEXT=<name>' \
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
	@source "$(provider_tools)/operator.sh" "$(REPOSITORY_ROOT)"; \
		 exec bash "$(REPOSITORY_ROOT)/scripts/weights.sh" check

weights/download:
	@$(provider_inputs); route=$$(choose_network_interface "$$NETWORK_INTERFACE_INPUT" "$$NETWORK_INTERFACE_INPUT_ORIGIN"); \
		exec bash "$(REPOSITORY_ROOT)/scripts/weights.sh" download "$$NMR_SELECTED_DOCKER_ENDPOINT" "$$route"

benchmark/devices:
	@$(PYTHON) -m benchmark_tools.host devices

benchmark:
	@bash "$(REPOSITORY_ROOT)/scripts/benchmark.sh"

benchmark/verify:
	@test -n '$(RUN)' || { printf '%s\n' 'Set RUN to one retained benchmark run.' >&2; exit 2; }
	@$(PYTHON) -m benchmark_tools.archive '$(RUN)'

release/write release/check release/install:
	@source "$(provider_tools)/operator.sh" "$(REPOSITORY_ROOT)"; \
		runners=$$($(PYTHON) -I -S -B -m make.checkpoint runners); runner=$$(choose RUNNER "$$runners"); \
		release=$$(choose RELEASE); archive=$$(choose ARCHIVE); operation='$(@F)'; \
		if [[ $$operation == check || $$operation == install ]]; then declaration=$$(choose DECLARATION); else declaration=; fi; \
		exec bash "$(REPOSITORY_ROOT)/scripts/checkpoint-release.sh" "$$operation" "$$runner" "$$release" "$$archive" "$$declaration"

checkpoint/import:
	@$(provider_inputs); runners=$$($(PYTHON) -I -S -B -m make.checkpoint runners); \
		runner=$$(choose RUNNER "$$runners"); release=$$(choose RELEASE); archive=$$(choose ARCHIVE); \
		exec bash "$(REPOSITORY_ROOT)/scripts/checkpoint-volume.sh" import "$$runner" "$$release" "$$archive"

checkpoint/recover:
	@$(provider_inputs); volume=$$(choose VOLUME); confirmation=$$(choose CONFIRM); \
		exec bash "$(REPOSITORY_ROOT)/scripts/checkpoint-volume.sh" recover "$$volume" "$$confirmation"

upstream-contracts/check upstream-contracts/write:
	@test -n '$(NMR_API_V1_DIR)' -a -n '$(RELEASE)' || {
		printf '%s\n' 'Set NMR_API_V1_DIR and RELEASE.' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmr_api_projection '$(@F)' \
		"$(REPOSITORY_ROOT)" '$(NMR_API_V1_DIR)' '$(RELEASE)'

# This multi-role scientific topology has a fixed domain recipe; shared suite
# targets still own ordinary single-service tests.
test/scientific-service:
	@$(provider_inputs); campaign=$$(choose CAMPAIGN "normal startup-hf-hold startup-chf-hold startup-hf-kill startup-chf-kill handoff-hf handoff-chf delivery-hf delivery-chf idle-hf idle-chf active-hf-kill active-chf-kill active-hf-hold active-chf-hold active-hf-cleanup active-chf-cleanup"); \
		arguments=(); case "$$campaign" in \
		 normal) ;; \
		 startup-*) arguments+=(--startup-fault "$${campaign#startup-}" --baseline "$$(choose BASELINE)") ;; \
		 handoff-*) arguments+=(--handoff-kill "$${campaign#handoff-}") ;; \
		 delivery-*) arguments+=(--delivery-loss "$${campaign#delivery-}") ;; \
		 idle-*) arguments+=(--idle-kill "$${campaign#idle-}" --baseline "$$(choose BASELINE)") ;; \
		 active-*) arguments+=(--active-fault "$${campaign#active-}" --baseline "$$(choose BASELINE)") ;; \
		 esac; exec bash "$(REPOSITORY_ROOT)/scripts/scientific-service-test.sh" "$${arguments[@]}"
