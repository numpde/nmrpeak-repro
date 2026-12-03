# The same operator selection and lifecycle entrypoints as Chef/Mol/Magnet.
override export REPRO_EXPLICIT_INPUTS := $(foreach name,DOCKER_CONTEXT DEPLOYMENT PROFILE,$(if $(filter command line,$(origin $(name))),$(name)))
override export REPRO_DOCKER_CONTEXT := $(value DOCKER_CONTEXT)
override export REPRO_DEPLOYMENT := $(value DEPLOYMENT)
override export REPRO_PROFILE := $(value PROFILE)
unexport DEPLOYMENT PROFILE
.PHONY: up down config status logs
up down:
	@test "$(NMRPEAK_TEST_UID)" -ne 0 -a "$(NMRPEAK_TEST_GID)" -ne 0 || { printf '%s\n' 'Run NMRPeak runtime operations as a non-root operator.' >&2; exit 2; }; \
	source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	deployment=$$(choose DEPLOYMENT '$(notdir $(patsubst %/,%,$(wildcard deployments/*/)))'); \
	select_docker; \
	exec bash "$(REPOSITORY_ROOT)/make/deploy.sh" "$@" "$$docker_host" "$$deployment"

config status logs:
	@test "$(NMRPEAK_TEST_UID)" -ne 0 -a "$(NMRPEAK_TEST_GID)" -ne 0 || { printf '%s\n' 'Run NMRPeak runtime operations as a non-root operator.' >&2; exit 2; }; \
	source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	deployment=$$(choose DEPLOYMENT '$(notdir $(patsubst %/,%,$(wildcard deployments/*/)))'); \
	select_docker; \
	PYTHONPATH="$(REPOSITORY_ROOT)" python3 -B -m make.runtime "$@" --host "$$docker_host" --deployment "$$deployment"

.PHONY: build
build:
	@test "$(NMRPEAK_TEST_UID)" -ne 0 -a "$(NMRPEAK_TEST_GID)" -ne 0 || { printf '%s\n' 'Run NMRPeak builds as a non-root operator.' >&2; exit 2; }; \
	source make/bootstrap/acquisition/tools/operator.sh "$(REPOSITORY_ROOT)"; \
	profile=$$(choose PROFILE 'provider nmrpeak_hf_v1-cpu-x86_64 nmrpeak_chf_v1-cpu-x86_64'); \
	select_docker; \
	export NMRPEAK_DOCKER_HOST="$$docker_host"; \
	case "$$profile" in \
		provider) PYTHON="$(PYTHON)" bash scripts/provider-image.sh ;; \
		nmrpeak_hf_v1-cpu-x86_64|nmrpeak_chf_v1-cpu-x86_64) PYTHON="$(PYTHON)" bash scripts/runner-image.sh "$${profile%-cpu-x86_64}" cpu-x86_64 ;; \
	esac
