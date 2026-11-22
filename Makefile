unexport NETWORK_INTERFACE
override export NMRPEAK_NETWORK_INTERFACE_INPUT := $(if $(filter command line,$(origin NETWORK_INTERFACE)),$(value NETWORK_INTERFACE))
override export NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN := $(origin NETWORK_INTERFACE)
unexport WHEELHOUSE
override export NMRPEAK_WHEELHOUSE_INPUT := $(if $(filter command line,$(origin WHEELHOUSE)),$(value WHEELHOUSE))
override export NMRPEAK_WHEELHOUSE_INPUT_ORIGIN := $(origin WHEELHOUSE)
unexport NMRPEAK_DOCKER_CONTEXT_INPUT NMRPEAK_DOCKER_CONTEXT_INPUT_ORIGIN
override export NMRPEAK_DOCKER_CONTEXT_INPUT := $(if $(filter command line,$(origin DOCKER_CONTEXT)),$(value DOCKER_CONTEXT))
override export NMRPEAK_DOCKER_CONTEXT_INPUT_ORIGIN := $(origin DOCKER_CONTEXT)

override NMRPEAK_DOCKER_TARGETS := \
	benchmark benchmark/image/build benchmark/lock check/test-image \
	test/scientific-service test test/unit test/unit/benchmark test/contract test/integration test/repository test/repository/benchmark-image test/repository/bound-proxy test/repository/provider-image test/repository/image-wheel-report test/repository/operator-uid test/repository/wheelhouse-tool test/model-behavior-fixtures \
	test/live/failure-propagation test/live/failure-propagation/observe \
	test/live/success-propagation test/live/success-propagation/observe \
	test-image/base/build runner/image/build runner/image/build/all runner/lock/stage runner/lock/compiler/check runner/wheelhouse/acquire provider/wheelhouse/acquire provider/image/build \
	provider/deployment/config provider/deployment/up provider/deployment/update provider/deployment/status provider/deployment/down \
	provider/deployment/generation/remove provider/deployment/runtime-config/remove \
	provider/deployment/journal/inspect provider/deployment/journal/archive-closed provider/deployment/journal/retire \
	provider/identity-lock/remove provider/logs checkpoint/import checkpoint/recover packages/images/retire
# Resolve one endpoint if any requested goal uses Docker; DOCKER itself rejects unclassified Docker recipes.
override shquote = '$(subst ','"'"',$(1))'
unexport NMRPEAK_DOCKER_HOST
override NMRPEAK_DOCKER_HOST :=
override DOCKER = $(if $(NMRPEAK_DOCKER_HOST),docker --host "$$NMRPEAK_DOCKER_HOST",$(error Docker command used without context selection; add this goal to NMRPEAK_DOCKER_TARGETS))
ifneq ($(filter $(NMRPEAK_DOCKER_TARGETS),$(MAKECMDGOALS)),)
override export NMRPEAK_DOCKER_HOST := $(shell env -u NMRPEAK_DOCKER_HOST -u NMRPEAK_DOCKER_CONTEXT_INPUT -u NMRPEAK_DOCKER_CONTEXT_INPUT_ORIGIN -u NMRPEAK_DOCKER_ENDPOINT_INPUT -u DOCKER_CONTEXT -u DOCKER_HOST -u DOCKER_TLS -u DOCKER_TLS_VERIFY -u DOCKER_CERT_PATH bash "$(abspath $(dir $(lastword $(MAKEFILE_LIST))))/scripts/docker-context.sh" $(call shquote,$(origin DOCKER_CONTEXT)) $(call shquote,$(value DOCKER_CONTEXT)))
ifeq ($(strip $(NMRPEAK_DOCKER_HOST)),)
$(error Docker context selection failed; see the diagnostic above)
endif
unexport DOCKER_CONTEXT DOCKER_HOST DOCKER_TLS DOCKER_TLS_VERIFY DOCKER_CERT_PATH
override DOCKER = docker --host "$$NMRPEAK_DOCKER_HOST"
endif

override SHELL := bash
override .SHELLFLAGS := -eu -o pipefail -c
PYTHON ?= python3
override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
override NMRPEAK_TEST_UID := $(shell id -u)
override NMRPEAK_TEST_GID := $(shell id -g)
override NMRPEAK_TEST_CHECKOUT_KEY := $(shell printf '%s' "$(REPOSITORY_ROOT)" | sha256sum | cut -c1-12)
override NMRPEAK_TEST_BASE_KEY := $(shell "$(REPOSITORY_ROOT)/scripts/test-image-key.sh" "$(REPOSITORY_ROOT)")
override NMRPEAK_TEST_IMAGE := nmrpeak-repro/python-test:$(NMRPEAK_TEST_BASE_KEY)
override NMRPEAK_TEST_PROJECT := nmrpeak-repro-test-$(NMRPEAK_TEST_UID)-$(NMRPEAK_TEST_CHECKOUT_KEY)
override NMRPEAK_TEST_COMPOSE = env \
	NMRPEAK_TEST_IMAGE="$(NMRPEAK_TEST_IMAGE)" \
	NMRPEAK_TEST_UID="$(NMRPEAK_TEST_UID)" \
	NMRPEAK_TEST_GID="$(NMRPEAK_TEST_GID)" \
	NMRPEAK_TEST_CHECKOUT="$(REPOSITORY_ROOT)" \
	$(DOCKER) compose --env-file /dev/null \
	-p "$(NMRPEAK_TEST_PROJECT)" -f compose/test.yml
override NMRPEAK_TEST_NON_ROOT_GUARD = if [[ "$(NMRPEAK_TEST_UID)" == 0 || "$(NMRPEAK_TEST_GID)" == 0 || "$(NMRPEAK_TEST_UID)" == 65532 ]]; then printf '%s\n' 'Containerized tests require a non-root invoking user distinct from provider UID 65532.' >&2; exit 2; fi
.DEFAULT_GOAL := help

.PHONY: provider-tools/verify-checked-in-source-hashes provider-tools/update-checked-in-source-from-pinned-release provider-tools/import-checked-in-source
provider-tools/verify-checked-in-source-hashes:
	@$(PYTHON) -I -S -B bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir bootstrap/acquisition

provider-tools/update-checked-in-source-from-pinned-release:
	@$(PYTHON) -I -S -B bootstrap/acquisition/acquisition_tool/source_update.py update --source-dir bootstrap/acquisition --pin-file requirements.provider-tools-source.json

provider-tools/import-checked-in-source: private export SOURCE_ARCHIVE_INPUT := $(if $(filter command line,$(origin INPUT_RELEASE_ARCHIVE)),$(value INPUT_RELEASE_ARCHIVE))
provider-tools/import-checked-in-source:
	@test -n "$${SOURCE_ARCHIVE_INPUT}" || { printf '%s\n' 'Set INPUT_RELEASE_ARCHIVE=<archive path> on the Make command line.' >&2; exit 2; }
	@$(PYTHON) -I -S -B bootstrap/acquisition/acquisition_tool/source_update.py import --source-dir bootstrap/acquisition --pin-file requirements.provider-tools-source.json --archive "$${SOURCE_ARCHIVE_INPUT}"

export BENCHMARK_DEVICES = $(or $(DEVICES),all)
export BENCHMARK_MODELS = $(or $(MODELS),hf chf)
export BENCHMARK_CASES = $(CASES)
export BENCHMARK_REPETITIONS = $(or $(REPETITIONS),20)
export BENCHMARK_WARMUPS = $(or $(WARMUPS),3)
export BENCHMARK_THREADS = $(or $(THREADS),8)
export BENCHMARK_TIMEOUT = $(or $(TIMEOUT),7200)

.PHONY: benchmark benchmark/image/build benchmark/devices benchmark/lock benchmark/verify packages/images/retire
packages/images/retire:
	@PYTHONDONTWRITEBYTECODE=1 $(PYTHON) "$(REPOSITORY_ROOT)/scripts/retire-images.py"

benchmark:
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		$(PYTHON) -m benchmark_tools.host run

benchmark/image/build:
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		[[ "$$NMRPEAK_WHEELHOUSE_INPUT_ORIGIN" == 'command line' && -n "$$NMRPEAK_WHEELHOUSE_INPUT" ]] || { echo 'Set WHEELHOUSE on the make command line.' >&2; exit 2; }; \
		source "$(REPOSITORY_ROOT)/scripts/network-interface.sh"; select_network_interface; \
		export NMRPEAK_NETWORK_INTERFACE_INPUT="$$NETWORK_INTERFACE_SELECTED" NMRPEAK_NETWORK_INTERFACE_INPUT_ORIGIN='command line'; \
		PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/runner-image.sh" all cpu-x86_64; \
		PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/runner-image.sh" benchmark benchmark-cu128; \
		$(PYTHON) -m benchmark_tools.host build

benchmark/devices:
	@$(PYTHON) -m benchmark_tools.host devices

benchmark/lock:
	@source "$(REPOSITORY_ROOT)/scripts/network-interface.sh"; select_network_interface; $(PYTHON) -m benchmark_tools.host lock

benchmark/verify: private export BENCHMARK_RUN := $(value RUN)
benchmark/verify:
	@$(PYTHON) -m benchmark_tools.archive "$$BENCHMARK_RUN"

.PHONY: help check/source check/test-image checkpoint/import checkpoint/recover provider/deployment/config provider/deployment/down provider/deployment/generation/remove provider/deployment/init provider/deployment/journal/inspect provider/deployment/journal/retire provider/deployment/status provider/deployment/up provider/deployment/update provider/identity-lock/remove provider/image/build provider/logs release/check release/install release/write runner/image/build runner/image/build/all runner/lock/apply runner/lock/check runner/lock/stage test test-image/base/build test/contract test/integration test/live/failure-propagation test/live/failure-propagation/observe test/live/success-propagation test/live/success-propagation/observe test/model-behavior-fixtures test/repository test/unit upstream-contracts/check upstream-contracts/write weights/check weights/download
.PHONY: test/unit/benchmark test/repository/benchmark-image test/repository/bound-proxy test/repository/provider-image test/repository/image-wheel-report test/repository/operator-uid test/repository/wheelhouse-tool wheelhouse/tool runner/wheelhouse/acquire provider/wheelhouse/acquire runner/lock/compiler/check

help:
	@printf '%s\n' \
		'NMR API provider' \
		'' \
		'Docker operations require DOCKER_CONTEXT=<local Unix-socket context> or an interactive selection.' \
		'  Example: make test DOCKER_CONTEXT=science' \
		'' \
		'Verify this checkout:' \
		'  make benchmark/image/build WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'  make benchmark [DEVICES="all|cpu|GPU-<uuid> ..."] [MODELS="hf chf"] [CASES="small medium long"]' \
		'      Compare the current CPU stack and matched CPU/GPU stack; save benchmark/<UTC>-<sha>/.' \
		'  make benchmark/devices' \
		'      List GPU identities; see docs/benchmark.md for measurements and resource use.' \
		'  make benchmark/verify RUN=benchmark/<UTC>-<sha>' \
		'      Check archived bytes and reproduce the report offline without changing the evidence.' \
		'  make test DOCKER_CONTEXT=<name>' \
		'      Run the complete default lane in the pinned, networkless test container.' \
		'      One read-only source snapshot excludes credentials, deployment state, weights, and ignored files.' \
		'  make test-image/base/build WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'      Prepare the dependency image using an explicitly selected network route.' \
		'      Ordinary test targets never pull images or use the network.' \
		'  make test/unit' \
		'  make test/unit/benchmark' \
		'  make test/contract' \
		'  make test/integration' \
		'  make test/model-behavior-fixtures' \
		'  make test/repository' \
		'  make test/repository/benchmark-image' \
		'  make test/repository/bound-proxy' \
		'  make test/repository/provider-image' \
		'  make test/repository/image-wheel-report' \
		'  make test/repository/operator-uid' \
		'  make test/repository/wheelhouse-tool' \
		'      Run one part of the default lane.' \
		'  make test/live/failure-propagation ... CONFIRM_PERSISTENT_JOBS=1' \
		'      Opt in to persistent HF/CHF Jobs against a deployed API; see tests/live/README.md.' \
		'  make test/live/failure-propagation/observe ...' \
		'      Recheck the signed API evidence in an existing owner-only state file.' \
		'  make test/live/success-propagation ... CONFIRM_PERSISTENT_JOBS=1' \
		'      Opt in to successful HF/CHF generation and Analysis Result verification.' \
		'  make test/live/success-propagation/observe ...' \
		'      Recheck successful Attempts and Results without creating or opening Jobs.' \
		'  make check/source' \
		'      Verify the pinned NMRPeak and Uni-Core source closure.' \
		'  make upstream-contracts/check NMR_API_V1_DIR=<path> RELEASE=<revision>' \
		'      Check the retained historical NMR API source projection.' \
		'  make upstream-contracts/write NMR_API_V1_DIR=<path> RELEASE=<revision>' \
		'      Replace that historical source projection after reviewing its selected revision.' \
		'' \
		'Prepare public checkpoints:' \
		'  make weights/download [INTERFACE=<name>]' \
		'      Resume the pinned Zenodo download and verify its size and MD5; omit INTERFACE for normal routing.' \
		'  make weights/check' \
		'      Verify the complete local archive without network access.' \
		'  make release/write RUNNER=<runner> RELEASE=<name> ARCHIVE=<zip>' \
		'      Print a candidate declaration without changing the checkout.' \
		'  make release/check RUNNER=<runner> RELEASE=<name> ARCHIVE=<zip> DECLARATION=<json>' \
		'      Verify the named release declaration and its selected archive member.' \
		'  make release/install RUNNER=<runner> RELEASE=<name> ARCHIVE=<zip> DECLARATION=<json>' \
		'      Install a reviewed declaration without replacement.' \
		'  make checkpoint/import RUNNER=<runner> RELEASE=<name> ARCHIVE=<zip> DOCKER_CONTEXT=<name>' \
		'      Stream the checkpoint named by the installed release into its Docker volume without loading it.' \
		'  make checkpoint/recover VOLUME=<volume> CONFIRM=<volume>' \
		'      Repair an interrupted checkpoint volume after exact confirmation.' \
		'' \
		'Build provider and runner images:' \
		'  make wheelhouse/tool WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>]' \
		'      Reuse or acquire the pinned shared wheelhouse tool.' \
		'  make provider/wheelhouse/acquire WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'      Acquire the locked provider dependencies into the shared wheelhouse.' \
		'  make provider/image/build WHEELHOUSE=<directory> DOCKER_CONTEXT=<name>' \
		'      Build the provider from a clean checkout using the selected wheelhouse; dependency installation has no network.' \
		'  make provider-tools/verify-checked-in-source-hashes' \
		'      Verify acquisition source offline against its embedded manifest.' \
		'  make provider-tools/update-checked-in-source-from-pinned-release' \
		'  make provider-tools/import-checked-in-source INPUT_RELEASE_ARCHIVE=<path>' \
		'      With acquisitions/builds quiescent, replace source using the reviewed acquisition pin.' \
		'  make packages/images/retire DOCKER_CONTEXT=<name>' \
		'      Retire obsolete owned images while protecting retained deployments and containers.' \
		'  make runner/lock/stage TARGET=<target> [NETWORK_INTERFACE=<name|system>]' \
		'      Resolve dependencies and stage a candidate outside the checkout using the selected route.' \
		'  make runner/lock/check TARGET=<target>' \
		'      Verify the committed dependency lock without network access.' \
		'  make runner/lock/compiler/check TARGET=cpu-x86_64 WHEELHOUSE=<directory> DOCKER_CONTEXT=<name>' \
		'      Smoke-check the pinned compiler offline with one locked wheel.' \
		'  make runner/lock/apply TARGET=<target>' \
		'      Replace the committed lock with the verified staged candidate.' \
		'  make runner/image/build RUNNER=<runner> TARGET=<target> WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'      Build one runner image from committed inputs; select an interface for system dependencies.' \
		'  make runner/image/build/all TARGET=<target> WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'      Discover and build every model runner from one admitted committed revision; benchmark remains separate.' \
		'  make runner/wheelhouse/acquire TARGET=<cpu-x86_64|benchmark-cu128> WHEELHOUSE=<directory> [NETWORK_INTERFACE=<name|system>] DOCKER_CONTEXT=<name>' \
		'      Acquire the selected locked runner or benchmark wheels into the shared pool.' \
		'' \
		'Operate a named deployment:' \
		'  make provider/deployment/init DEPLOYMENT=<name>' \
		'      Create config/deployments/<name>/deployment.toml and provider.toml templates.' \
		'      Set provider.toml [shared].project and gid to the host shared deployment values.' \
		'  make provider/deployment/config DEPLOYMENT=<name>' \
		'      Read that configuration and print a reviewed plan using a temporary networkless projection container.' \
		'      It changes no persistent deployment state or shared services.' \
		'      The shared package derives both socket grants from provider.toml [shared].' \
		'  make provider/deployment/up DEPLOYMENT=<name> EXPECTED_PLAN_SHA256=<config-output-sha256>' \
		'      Start or replace this NMRPeak provider deployment using its reviewed shared socket grants.' \
		'      Borrows the shared proxy and outbox; it does not start, stop, or reconfigure them.' \
	'  make provider/deployment/update DEPLOYMENT=<name> WHEELHOUSE=<directory> DOCKER_CONTEXT=<name>' \
	'      Build the provider locally, show the resolved plan, drain safely, apply it, and verify the running image IDs.' \
	'      Retains the proxy, outbox, credentials, journal, checkpoints, and frozen generations.' \
		'  make provider/deployment/status DEPLOYMENT=<name>' \
		'      Report the owned provider and runner container state.' \
		'  make provider/deployment/journal/inspect DEPLOYMENT=<name> [ATTEMPT_REF=<ref>]' \
		'      Includes one retained diagnostic history; select ATTEMPT_REF to inspect another.' \
		'  make provider/deployment/journal/archive-closed DEPLOYMENT=<name> ATTEMPT_REF=<ref> RECORD_DIGEST=<sha256> FROZEN_GENERATION=<sha256> REASON=<text>' \
		'      Archive reviewed held work only after API-confirmed closure; see notes/002_closed_attempt_archival.txt.' \
		'      Inspect retained work in a stopped deployment without publishing or changing it.' \
		'  make provider/logs DEPLOYMENT=<name>' \
		'      Follow logs from the running owned provider.' \
		'  make provider/deployment/down DEPLOYMENT=<name>' \
		'      Stop the deployment; preserve config, credentials, journals, generations, images, checkpoint volumes, and identity locks.' \
		'' \
		'Exceptional removal:' \
		'  make provider/deployment/generation/remove DEPLOYMENT=<name> FROZEN_GENERATION=<id> CONFIRM=<id>' \
		'      Remove one unreferenced frozen generation after exact confirmation.' \
		'  make provider/deployment/runtime-config/remove DEPLOYMENT=<name> RUNTIME_CONFIG=<id> CONFIRM=<id>' \
		'      Remove one stopped, unmounted, nonselected captured runtime config.' \
		'      Direct Docker and filesystem operators must not add borrowers during removal.' \
		'  make provider/deployment/journal/retire DEPLOYMENT=<name> CONFIRM=<full-journal-volume-name>' \
		'      Delete the entire stopped journal, including retained commands, diagnostics, and archives, after exact volume confirmation.' \
		'  make provider/identity-lock/remove PROVIDER_REF=<provider-ref> CONFIRM=<full-journal-volume-name>' \
		'      Remove one unused provider identity lock after exact confirmation.' \
		'  There is no blanket cleanup target.'

test: check/test-image
	@"$(REPOSITORY_ROOT)/scripts/container-test.sh" \
		"$(REPOSITORY_ROOT)" "$(NMRPEAK_TEST_IMAGE)" "$(NMRPEAK_TEST_PROJECT)" all

test-image/base/build:
	@source "$(REPOSITORY_ROOT)/scripts/network-interface.sh"; select_network_interface; \
		"$(REPOSITORY_ROOT)/scripts/test-image-base.sh" "$(REPOSITORY_ROOT)" "$$NETWORK_INTERFACE_SELECTED"

check/test-image:
	@$(NMRPEAK_TEST_NON_ROOT_GUARD); \
	image_id="$$($(DOCKER) image ls --quiet --no-trunc "$(NMRPEAK_TEST_IMAGE)")"; \
	if [[ -z "$$image_id" ]]; then \
		printf '%s\n' 'The exact local test dependency image is absent.' \
			'Run: make test-image/base/build WHEELHOUSE=<directory> NETWORK_INTERFACE=<name|system> DOCKER_CONTEXT=<name>' >&2; exit 2; \
	fi; \
	observed="$$($(DOCKER) image inspect "$$image_id" --format '{{index .Config.Labels "io.numpde.nmrpeak.test-base-key"}}')"; \
	if [[ "$$observed" != "$(NMRPEAK_TEST_BASE_KEY)" ]]; then \
		echo 'The local test image label does not match its requested dependency identity.' >&2; exit 2; \
	fi; \
	$(NMRPEAK_TEST_COMPOSE) config --quiet

test/unit test/contract test/integration test/repository test/model-behavior-fixtures: check/test-image
	@"$(REPOSITORY_ROOT)/scripts/container-test.sh" \
		"$(REPOSITORY_ROOT)" "$(NMRPEAK_TEST_IMAGE)" "$(NMRPEAK_TEST_PROJECT)" "$(@F)"

test/unit/benchmark test/repository/benchmark-image test/repository/bound-proxy test/repository/provider-image test/repository/image-wheel-report test/repository/operator-uid test/repository/wheelhouse-tool: check/test-image
	@"$(REPOSITORY_ROOT)/scripts/container-test.sh" \
		"$(REPOSITORY_ROOT)" "$(NMRPEAK_TEST_IMAGE)" "$(NMRPEAK_TEST_PROJECT)" "$(@F)"

wheelhouse/tool:
	@PYTHON="$(PYTHON)" bash "$(REPOSITORY_ROOT)/scripts/wheelhouse-tool.sh"

test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_API_ORIGIN_INPUT := $(value LIVE_API_ORIGIN)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_API_TOPOLOGY_INPUT := $(value LIVE_API_TOPOLOGY)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_USER_CREDENTIAL_INPUT := $(value LIVE_USER_CREDENTIAL)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_PROJECT_REF_INPUT := $(value LIVE_PROJECT_REF)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_PROVIDER_REF_INPUT := $(value LIVE_PROVIDER_REF)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_RUN_LABEL_INPUT := $(value LIVE_RUN_LABEL)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_STATE_INPUT := $(value LIVE_STATE)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_CA_CERTIFICATE_INPUT := $(value LIVE_CA_CERTIFICATE)
test/live/failure-propagation test/live/failure-propagation/observe: private export LIVE_SOURCE_REVISION_INPUT := $(value LIVE_SOURCE_REVISION)
test/live/failure-propagation test/live/failure-propagation/observe: private export CONFIRM_PERSISTENT_JOBS_INPUT := $(value CONFIRM_PERSISTENT_JOBS)
test/live/failure-propagation test/live/failure-propagation/observe: check/test-image
test/live/failure-propagation test/live/failure-propagation/observe:
	@test "$(origin LIVE_API_ORIGIN)" = command\ line || { echo 'LIVE_API_ORIGIN must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_API_TOPOLOGY)" = command\ line || { echo 'LIVE_API_TOPOLOGY must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_USER_CREDENTIAL)" = command\ line || { echo 'LIVE_USER_CREDENTIAL must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_PROJECT_REF)" = command\ line || { echo 'LIVE_PROJECT_REF must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_PROVIDER_REF)" = command\ line || { echo 'LIVE_PROVIDER_REF must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_RUN_LABEL)" = command\ line || { echo 'LIVE_RUN_LABEL must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_STATE)" = command\ line || { echo 'LIVE_STATE must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_SOURCE_REVISION)" = command\ line || { echo 'LIVE_SOURCE_REVISION must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_CA_CERTIFICATE)" = undefined -o "$(origin LIVE_CA_CERTIFICATE)" = command\ line || { echo 'LIVE_CA_CERTIFICATE must be set on the make command line' >&2; exit 2; }
	@if test "$@" = test/live/failure-propagation; then \
		test "$(origin CONFIRM_PERSISTENT_JOBS)" = command\ line -a "$$CONFIRM_PERSISTENT_JOBS_INPUT" = 1 || { echo 'set CONFIRM_PERSISTENT_JOBS=1 to create persistent Jobs' >&2; exit 2; }; \
	fi
	@set -- "$$(test "$@" = test/live/failure-propagation && printf run || printf observe)" \
		--api-origin "$$LIVE_API_ORIGIN_INPUT" --expected-topology "$$LIVE_API_TOPOLOGY_INPUT" \
		--credential /run/nmrpeak-live/credential.json --project-ref "$$LIVE_PROJECT_REF_INPUT" \
		--provider-ref "$$LIVE_PROVIDER_REF_INPUT" --run-label "$$LIVE_RUN_LABEL_INPUT" \
		--state "/run/nmrpeak-live/state/$$(basename -- "$$LIVE_STATE_INPUT")"; \
	if test -n "$$LIVE_CA_CERTIFICATE_INPUT"; then set -- "$$@" --ca-certificate /run/nmrpeak-live/ca.pem; fi; \
	if test "$@" = test/live/failure-propagation; then set -- "$$@" --confirm-persistent-jobs; fi; \
	"$(REPOSITORY_ROOT)/scripts/container-live-test.sh" \
		"$(REPOSITORY_ROOT)" "$(NMRPEAK_TEST_IMAGE)" "$(NMRPEAK_TEST_PROJECT)" \
		"$$LIVE_SOURCE_REVISION_INPUT" "$$LIVE_USER_CREDENTIAL_INPUT" \
		"$$LIVE_STATE_INPUT" "$$LIVE_CA_CERTIFICATE_INPUT" \
		tests.live.failure_propagation -- "$$@"

test/live/success-propagation test/live/success-propagation/observe: private export LIVE_API_ORIGIN_INPUT := $(value LIVE_API_ORIGIN)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_API_TOPOLOGY_INPUT := $(value LIVE_API_TOPOLOGY)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_USER_CREDENTIAL_INPUT := $(value LIVE_USER_CREDENTIAL)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_PROJECT_REF_INPUT := $(value LIVE_PROJECT_REF)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_PROVIDER_REF_INPUT := $(value LIVE_PROVIDER_REF)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_RUN_LABEL_INPUT := $(value LIVE_RUN_LABEL)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_STATE_INPUT := $(value LIVE_STATE)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_CA_CERTIFICATE_INPUT := $(value LIVE_CA_CERTIFICATE)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_LANE_INPUT := $(value LIVE_LANE)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_EXPECTED_HF_CHECKPOINT_INPUT := $(value LIVE_EXPECTED_HF_CHECKPOINT)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_EXPECTED_CHF_CHECKPOINT_INPUT := $(value LIVE_EXPECTED_CHF_CHECKPOINT)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_EXPECTED_HF_IMAGE_INPUT_ID_INPUT := $(value LIVE_EXPECTED_HF_IMAGE_INPUT_ID)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_EXPECTED_CHF_IMAGE_INPUT_ID_INPUT := $(value LIVE_EXPECTED_CHF_IMAGE_INPUT_ID)
test/live/success-propagation test/live/success-propagation/observe: private export LIVE_SOURCE_REVISION_INPUT := $(value LIVE_SOURCE_REVISION)
test/live/success-propagation test/live/success-propagation/observe: private export CONFIRM_PERSISTENT_JOBS_INPUT := $(value CONFIRM_PERSISTENT_JOBS)
test/live/success-propagation test/live/success-propagation/observe: check/test-image
test/live/success-propagation test/live/success-propagation/observe:
	@test "$(origin LIVE_API_ORIGIN)" = command\ line || { echo 'LIVE_API_ORIGIN must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_API_TOPOLOGY)" = command\ line || { echo 'LIVE_API_TOPOLOGY must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_USER_CREDENTIAL)" = command\ line || { echo 'LIVE_USER_CREDENTIAL must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_PROJECT_REF)" = command\ line || { echo 'LIVE_PROJECT_REF must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_PROVIDER_REF)" = command\ line || { echo 'LIVE_PROVIDER_REF must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_RUN_LABEL)" = command\ line || { echo 'LIVE_RUN_LABEL must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_STATE)" = command\ line || { echo 'LIVE_STATE must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_SOURCE_REVISION)" = command\ line || { echo 'LIVE_SOURCE_REVISION must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_EXPECTED_HF_CHECKPOINT)" = command\ line || { echo 'LIVE_EXPECTED_HF_CHECKPOINT must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_EXPECTED_CHF_CHECKPOINT)" = command\ line || { echo 'LIVE_EXPECTED_CHF_CHECKPOINT must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_EXPECTED_HF_IMAGE_INPUT_ID)" = command\ line || { echo 'LIVE_EXPECTED_HF_IMAGE_INPUT_ID must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_EXPECTED_CHF_IMAGE_INPUT_ID)" = command\ line || { echo 'LIVE_EXPECTED_CHF_IMAGE_INPUT_ID must be set on the make command line' >&2; exit 2; }
	@test "$(origin LIVE_CA_CERTIFICATE)" = undefined -o "$(origin LIVE_CA_CERTIFICATE)" = command\ line || { echo 'LIVE_CA_CERTIFICATE must be set on the make command line' >&2; exit 2; }
	@if test "$@" = test/live/success-propagation; then \
		test "$(origin CONFIRM_PERSISTENT_JOBS)" = command\ line -a "$$CONFIRM_PERSISTENT_JOBS_INPUT" = 1 || { echo 'set CONFIRM_PERSISTENT_JOBS=1 to create persistent Jobs' >&2; exit 2; }; \
	fi
	@set -- "$$(test "$@" = test/live/success-propagation && printf run || printf observe)" \
		--api-origin "$$LIVE_API_ORIGIN_INPUT" --expected-topology "$$LIVE_API_TOPOLOGY_INPUT" \
		--credential /run/nmrpeak-live/credential.json --project-ref "$$LIVE_PROJECT_REF_INPUT" \
		--provider-ref "$$LIVE_PROVIDER_REF_INPUT" --run-label "$$LIVE_RUN_LABEL_INPUT" \
		--state "/run/nmrpeak-live/state/$$(basename -- "$$LIVE_STATE_INPUT")" \
		--expected-hf-checkpoint "$$LIVE_EXPECTED_HF_CHECKPOINT_INPUT" \
		--expected-chf-checkpoint "$$LIVE_EXPECTED_CHF_CHECKPOINT_INPUT" \
		--expected-hf-image-input "$$LIVE_EXPECTED_HF_IMAGE_INPUT_ID_INPUT" \
		--expected-chf-image-input "$$LIVE_EXPECTED_CHF_IMAGE_INPUT_ID_INPUT"; \
	if test -n "$$LIVE_CA_CERTIFICATE_INPUT"; then set -- "$$@" --ca-certificate /run/nmrpeak-live/ca.pem; fi; \
	if test -n "$$LIVE_LANE_INPUT"; then set -- "$$@" --lane "$$LIVE_LANE_INPUT"; fi; \
	if test "$@" = test/live/success-propagation; then set -- "$$@" --confirm-persistent-jobs; fi; \
	"$(REPOSITORY_ROOT)/scripts/container-live-test.sh" \
		"$(REPOSITORY_ROOT)" "$(NMRPEAK_TEST_IMAGE)" "$(NMRPEAK_TEST_PROJECT)" \
		"$$LIVE_SOURCE_REVISION_INPUT" "$$LIVE_USER_CREDENTIAL_INPUT" \
		"$$LIVE_STATE_INPUT" "$$LIVE_CA_CERTIFICATE_INPUT" \
		tests.live.success_propagation -- "$$@"

check/source:
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmrpeak_source "$(REPOSITORY_ROOT)"

weights/check:
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmrpeak_weights check "$(REPOSITORY_ROOT)"

weights/download: private export INTERFACE_INPUT := $(value INTERFACE)
weights/download:
	@test "$(origin INTERFACE)" = undefined -o "$(origin INTERFACE)" = command\ line || { echo 'INTERFACE must be set on the make command line' >&2; exit 2; }
	@test "$(origin INTERFACE)" = undefined -o -n "$$INTERFACE_INPUT" || { echo 'INTERFACE must not be empty when supplied' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmrpeak_weights download \
		"$(REPOSITORY_ROOT)" --interface "$$INTERFACE_INPUT"

upstream-contracts/check upstream-contracts/write: private export NMR_API_V1_DIR_INPUT := $(value NMR_API_V1_DIR)
upstream-contracts/check upstream-contracts/write: private export RELEASE_INPUT := $(value RELEASE)
upstream-contracts/check upstream-contracts/write:
	@test "$(origin NMR_API_V1_DIR)" = command\ line || { echo 'NMR_API_V1_DIR must be set on the make command line' >&2; exit 2; }
	@test "$(origin RELEASE)" = command\ line || { echo 'RELEASE must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m repository_checks.nmr_api_projection "$(@F)" \
		"$(REPOSITORY_ROOT)" "$$NMR_API_V1_DIR_INPUT" "$$RELEASE_INPUT"

runner/lock/stage runner/lock/check runner/lock/apply: private export TARGET_INPUT := $(value TARGET)
runner/lock/stage runner/lock/check runner/lock/apply:
	@test "$(origin TARGET)" = command\ line || { echo 'TARGET must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/runner-lock.sh" "$(@F)" "$$TARGET_INPUT"

runner/lock/compiler/check: private export TARGET_INPUT := $(value TARGET)
runner/lock/compiler/check:
	@test "$(origin TARGET)" = command\ line || { echo 'TARGET must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" bash "$(REPOSITORY_ROOT)/scripts/runner-lock-compiler-check.sh" "$$TARGET_INPUT"

runner/image/build runner/image/build/all: private export RUNNER_INPUT := $(value RUNNER)
runner/image/build runner/image/build/all: private export TARGET_INPUT := $(value TARGET)
runner/image/build runner/image/build/all:
	@case "$@" in \
		runner/image/build/all) \
			test "$(origin RUNNER)" = undefined || { echo 'Omit RUNNER: this target builds all declared model runners' >&2; exit 2; }; \
			selection=all ;; \
		*) \
			test "$(origin RUNNER)" = command\ line || { echo 'RUNNER must be set on the make command line' >&2; exit 2; }; \
			selection="$$RUNNER_INPUT" ;; \
		esac; \
		test "$(origin TARGET)" = command\ line || { echo 'TARGET must be set on the make command line' >&2; exit 2; }; \
		PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/runner-image.sh" "$$selection" "$$TARGET_INPUT"

runner/wheelhouse/acquire: private export TARGET_INPUT := $(value TARGET)
runner/wheelhouse/acquire:
	@test "$(origin TARGET)" = command\ line || { echo 'TARGET must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" bash "$(REPOSITORY_ROOT)/scripts/runner-wheelhouse.sh" "$$TARGET_INPUT"

provider/wheelhouse/acquire:
	@PYTHON="$(PYTHON)" bash "$(REPOSITORY_ROOT)/scripts/runner-wheelhouse.sh" provider

provider/image/build:
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/provider-image.sh"

provider/deployment/update: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/update:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin LOCALHOST_CA_CERTIFICATE)" != command\ line || { echo 'Configure API trust in provider.toml instead of LOCALHOST_CA_CERTIFICATE' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/provider-image.sh"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment update "$$DEPLOYMENT_INPUT"

provider/deployment/init: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/init:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment init "$$DEPLOYMENT_INPUT"

provider/deployment/config: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/config:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin LOCALHOST_CA_CERTIFICATE)" != command\ line || { echo 'Configure API trust in provider.toml instead of LOCALHOST_CA_CERTIFICATE' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment config "$$DEPLOYMENT_INPUT"

provider/deployment/up: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/up: private export EXPECTED_PLAN_SHA256_INPUT := $(value EXPECTED_PLAN_SHA256)
provider/deployment/up:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin EXPECTED_PLAN_SHA256)" = command\ line || { echo 'EXPECTED_PLAN_SHA256 must be set on the make command line from the reviewed config output' >&2; exit 2; }
	@test "$(origin LOCALHOST_CA_CERTIFICATE)" != command\ line || { echo 'Configure API trust in provider.toml instead of LOCALHOST_CA_CERTIFICATE' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment up "$$DEPLOYMENT_INPUT" \
		--expected-plan-sha256 "$$EXPECTED_PLAN_SHA256_INPUT"

provider/deployment/status provider/deployment/down: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/status provider/deployment/down:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment "$(@F)" "$$DEPLOYMENT_INPUT"

provider/logs: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/logs:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment logs "$$DEPLOYMENT_INPUT"

provider/identity-lock/remove: private export PROVIDER_REF_INPUT := $(value PROVIDER_REF)
provider/identity-lock/remove: private export CONFIRM_INPUT := $(value CONFIRM)
provider/identity-lock/remove:
	@test "$(origin PROVIDER_REF)" = command\ line || { echo 'PROVIDER_REF must be set on the make command line' >&2; exit 2; }
	@test "$(origin CONFIRM)" = command\ line || { echo 'CONFIRM must be set on the make command line' >&2; exit 2; }
	@PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_volumes identity-lock-remove \
		"$$PROVIDER_REF_INPUT" "$$CONFIRM_INPUT"

provider/deployment/generation/remove: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/generation/remove: private export FROZEN_GENERATION_INPUT := $(value FROZEN_GENERATION)
provider/deployment/generation/remove: private export CONFIRM_INPUT := $(value CONFIRM)
provider/deployment/generation/remove:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin FROZEN_GENERATION)" = command\ line || { echo 'FROZEN_GENERATION must be set on the make command line' >&2; exit 2; }
	@test "$(origin CONFIRM)" = command\ line || { echo 'CONFIRM must be set on the make command line' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment generation-remove \
		"$$DEPLOYMENT_INPUT" --frozen-generation "$$FROZEN_GENERATION_INPUT" \
		--confirm "$$CONFIRM_INPUT"

.PHONY: provider/deployment/runtime-config/remove
provider/deployment/runtime-config/remove: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/runtime-config/remove: private export RUNTIME_CONFIG_INPUT := $(value RUNTIME_CONFIG)
provider/deployment/runtime-config/remove: private export CONFIRM_INPUT := $(value CONFIRM)
provider/deployment/runtime-config/remove:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin RUNTIME_CONFIG)" = command\ line || { echo 'RUNTIME_CONFIG must be set on the make command line' >&2; exit 2; }
	@test "$(origin CONFIRM)" = command\ line || { echo 'CONFIRM must be set on the make command line' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment runtime-config-remove \
		"$$DEPLOYMENT_INPUT" --runtime-config "$$RUNTIME_CONFIG_INPUT" --confirm "$$CONFIRM_INPUT"

provider/deployment/journal/inspect: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/journal/inspect: private export ATTEMPT_REF_INPUT := $(value ATTEMPT_REF)
provider/deployment/journal/inspect:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		set -- journal-inspect "$$DEPLOYMENT_INPUT"; \
		if test -n "$$ATTEMPT_REF_INPUT"; then set -- "$$@" --execution-attempt-ref "$$ATTEMPT_REF_INPUT"; fi; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment "$$@"

.PHONY: provider/deployment/journal/archive-closed
provider/deployment/journal/archive-closed: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/journal/archive-closed: private export ATTEMPT_REF_INPUT := $(value ATTEMPT_REF)
provider/deployment/journal/archive-closed: private export RECORD_DIGEST_INPUT := $(value RECORD_DIGEST)
provider/deployment/journal/archive-closed: private export ARCHIVE_REASON_INPUT := $(value REASON)
provider/deployment/journal/archive-closed: private export FROZEN_GENERATION_INPUT := $(value FROZEN_GENERATION)
provider/deployment/journal/archive-closed:
	@test "$(origin LOCALHOST_CA_CERTIFICATE)" != command\ line || { echo 'Configure API trust in provider.toml instead of LOCALHOST_CA_CERTIFICATE' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		cd "$(CURDIR)" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(CURDIR)" \
		$(PYTHON) -m deployment.provider_deployment journal-archive-closed "$$DEPLOYMENT_INPUT" \
		--execution-attempt-ref "$$ATTEMPT_REF_INPUT" --record-digest "$$RECORD_DIGEST_INPUT" \
		--reason "$$ARCHIVE_REASON_INPUT" --frozen-generation "$$FROZEN_GENERATION_INPUT"

provider/deployment/journal/retire: private export DEPLOYMENT_INPUT := $(value DEPLOYMENT)
provider/deployment/journal/retire: private export CONFIRM_INPUT := $(value CONFIRM)
provider/deployment/journal/retire:
	@test "$(origin DEPLOYMENT)" = command\ line || { echo 'DEPLOYMENT must be set on the make command line' >&2; exit 2; }
	@test "$(origin CONFIRM)" = command\ line || { echo 'CONFIRM must be set on the make command line' >&2; exit 2; }
	@source "$(REPOSITORY_ROOT)/scripts/image-operation-lock.sh"; hold_image_operation_lock "$(REPOSITORY_ROOT)"; \
		PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$(REPOSITORY_ROOT)" \
		$(PYTHON) -m deployment.provider_deployment journal-retire \
		"$$DEPLOYMENT_INPUT" --confirm "$$CONFIRM_INPUT"

release/write release/check release/install: private export RUNNER_INPUT := $(value RUNNER)
release/write release/check release/install: private export RELEASE_INPUT := $(value RELEASE)
release/write release/check release/install: private export ARCHIVE_INPUT := $(value ARCHIVE)
release/check release/install: private export DECLARATION_INPUT := $(value DECLARATION)

release/write:
	@test "$(origin RUNNER)" = command\ line || { echo 'RUNNER must be set on the make command line' >&2; exit 2; }
	@test "$(origin RELEASE)" = command\ line || { echo 'RELEASE must be set on the make command line' >&2; exit 2; }
	@test "$(origin ARCHIVE)" = command\ line || { echo 'ARCHIVE must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/checkpoint-release.sh" \
		write "$$RUNNER_INPUT" "$$RELEASE_INPUT" "$$ARCHIVE_INPUT"

release/check:
	@test "$(origin RUNNER)" = command\ line || { echo 'RUNNER must be set on the make command line' >&2; exit 2; }
	@test "$(origin RELEASE)" = command\ line || { echo 'RELEASE must be set on the make command line' >&2; exit 2; }
	@test "$(origin ARCHIVE)" = command\ line || { echo 'ARCHIVE must be set on the make command line' >&2; exit 2; }
	@test "$(origin DECLARATION)" = command\ line || { echo 'DECLARATION must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/checkpoint-release.sh" \
		check "$$RUNNER_INPUT" "$$RELEASE_INPUT" "$$ARCHIVE_INPUT" "$$DECLARATION_INPUT"

release/install:
	@test "$(origin RUNNER)" = command\ line || { echo 'RUNNER must be set on the make command line' >&2; exit 2; }
	@test "$(origin RELEASE)" = command\ line || { echo 'RELEASE must be set on the make command line' >&2; exit 2; }
	@test "$(origin ARCHIVE)" = command\ line || { echo 'ARCHIVE must be set on the make command line' >&2; exit 2; }
	@test "$(origin DECLARATION)" = command\ line || { echo 'DECLARATION must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/checkpoint-release.sh" \
		install "$$RUNNER_INPUT" "$$RELEASE_INPUT" "$$ARCHIVE_INPUT" "$$DECLARATION_INPUT"

checkpoint/import: private export RUNNER_INPUT := $(value RUNNER)
checkpoint/import: private export RELEASE_INPUT := $(value RELEASE)
checkpoint/import: private export ARCHIVE_INPUT := $(value ARCHIVE)
checkpoint/import:
	@test "$(origin RUNNER)" = command\ line || { echo 'RUNNER must be set on the make command line' >&2; exit 2; }
	@test "$(origin RELEASE)" = command\ line || { echo 'RELEASE must be set on the make command line' >&2; exit 2; }
	@test "$(origin ARCHIVE)" = command\ line || { echo 'ARCHIVE must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/checkpoint-volume.sh" \
		import "$$RUNNER_INPUT" "$$RELEASE_INPUT" "$$ARCHIVE_INPUT"

checkpoint/recover: private export VOLUME_INPUT := $(value VOLUME)
checkpoint/recover: private export CONFIRM_INPUT := $(value CONFIRM)
checkpoint/recover:
	@test "$(origin VOLUME)" = command\ line || { echo 'VOLUME must be set on the make command line' >&2; exit 2; }
	@test "$(origin CONFIRM)" = command\ line || { echo 'CONFIRM must be set on the make command line' >&2; exit 2; }
	@PYTHON="$(PYTHON)" "$(REPOSITORY_ROOT)/scripts/checkpoint-volume.sh" \
		recover "$$VOLUME_INPUT" "$$CONFIRM_INPUT"

.PHONY: test/scientific-service
test/scientific-service: private export SCIENTIFIC_IMAGES_INPUT := $(value SCIENTIFIC_IMAGES)
test/scientific-service: private export SCIENTIFIC_OUTPUT_INPUT := $(value SCIENTIFIC_OUTPUT)
test/scientific-service: private export SCIENTIFIC_STARTUP_FAULT_INPUT := $(value SCIENTIFIC_STARTUP_FAULT)
test/scientific-service: private export SCIENTIFIC_BASELINE_INPUT := $(value SCIENTIFIC_BASELINE)
test/scientific-service: private export SCIENTIFIC_HANDOFF_KILL_INPUT := $(value SCIENTIFIC_HANDOFF_KILL)
test/scientific-service: private export SCIENTIFIC_DELIVERY_LOSS_INPUT := $(value SCIENTIFIC_DELIVERY_LOSS)
test/scientific-service: private export SCIENTIFIC_ACTIVE_FAULT_INPUT := $(value SCIENTIFIC_ACTIVE_FAULT)
test/scientific-service: private export SCIENTIFIC_IDLE_KILL_INPUT := $(value SCIENTIFIC_IDLE_KILL)
test/scientific-service: check/test-image
	@test "$(origin SCIENTIFIC_ACTIVE_KILL)" = undefined || { echo 'Use SCIENTIFIC_ACTIVE_FAULT=hf-kill or chf-kill; SCIENTIFIC_ACTIVE_KILL is no longer accepted' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_IMAGES)" = command\ line || { echo 'SCIENTIFIC_IMAGES must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_OUTPUT)" = command\ line || { echo 'SCIENTIFIC_OUTPUT must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_STARTUP_FAULT)" = undefined -o "$(origin SCIENTIFIC_STARTUP_FAULT)" = command\ line || { echo 'SCIENTIFIC_STARTUP_FAULT must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_BASELINE)" = undefined -o "$(origin SCIENTIFIC_BASELINE)" = command\ line || { echo 'SCIENTIFIC_BASELINE must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_HANDOFF_KILL)" = undefined -o "$(origin SCIENTIFIC_HANDOFF_KILL)" = command\ line || { echo 'SCIENTIFIC_HANDOFF_KILL must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_DELIVERY_LOSS)" = undefined -o "$(origin SCIENTIFIC_DELIVERY_LOSS)" = command\ line || { echo 'SCIENTIFIC_DELIVERY_LOSS must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_ACTIVE_FAULT)" = undefined -o "$(origin SCIENTIFIC_ACTIVE_FAULT)" = command\ line || { echo 'SCIENTIFIC_ACTIVE_FAULT must be selected on the command line' >&2; exit 2; }
	@test "$(origin SCIENTIFIC_IDLE_KILL)" = undefined -o "$(origin SCIENTIFIC_IDLE_KILL)" = command\ line || { echo 'SCIENTIFIC_IDLE_KILL must be selected on the command line' >&2; exit 2; }
	@$(PYTHON) -P "$(REPOSITORY_ROOT)/scripts/scientific-service-test.py" \
		--images "$$SCIENTIFIC_IMAGES_INPUT" --output "$$SCIENTIFIC_OUTPUT_INPUT" \
		--fixture-image "$(NMRPEAK_TEST_IMAGE)" \
		--startup-fault "$${SCIENTIFIC_STARTUP_FAULT_INPUT:-none}" --baseline "$$SCIENTIFIC_BASELINE_INPUT" \
		--handoff-kill "$${SCIENTIFIC_HANDOFF_KILL_INPUT:-none}" --delivery-loss "$${SCIENTIFIC_DELIVERY_LOSS_INPUT:-none}" \
		--active-fault "$${SCIENTIFIC_ACTIVE_FAULT_INPUT:-none}" --idle-kill "$${SCIENTIFIC_IDLE_KILL_INPUT:-none}"
