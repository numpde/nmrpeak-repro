# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM scratch AS wheel_inputs
COPY wheels/ /
FROM docker.io/library/python:3.14.10-slim-bookworm@sha256:59f6892d5620527923071f2ae8c374f90a9208728b70ff6e72e80d75ae2dc8ff AS installer
WORKDIR /opt/provider-tools/installer
COPY make/bootstrap/acquisition/type_requirements.py type_requirements.py
COPY make/bootstrap/acquisition/acquisition_tool/installer/tools/ tools/
COPY make/bootstrap/acquisition/acquisition_tool/installer/requirements/installer-release.json release.json
COPY make/bootstrap/acquisition/acquisition_tool/installer/wheels/ wheels/
RUN --network=none NMR_PROVIDER_TOOLS_IN_CONTAINER=1 python -B -m tools.installer --record release.json --pool wheels

FROM installer

RUN groupadd --gid 65532 nmrpeak \
    && useradd --uid 65532 --gid 65532 --home-dir /nonexistent \
        --shell /usr/sbin/nologin --no-create-home nmrpeak

WORKDIR /build
ENV PROVIDER_CORE_IN_CONTAINER=1
COPY requirements.lock ./
COPY dependencies/provider-core-api.lock dependencies/provider-core-source.txt dependencies/
RUN --network=none --mount=type=bind,from=wheel_inputs,target=/wheelhouse,ro \
    sed -E -i 's#https://github.com/numpde/nmr-provider-tools/releases/download/[^/]+/#file:///wheelhouse/#' \
        dependencies/provider-core-source.txt \
    && python -m pip install --no-cache-dir --no-index --find-links=/wheelhouse \
        --require-hashes --only-binary=:all: \
        --requirement requirements.lock

COPY pyproject.toml ./
COPY nmrpeak_provider/ nmrpeak_provider/
RUN python -m pip install --no-cache-dir --no-index --no-deps \
        --no-build-isolation . \
    && python -m pip check \
    && python -P -c 'import cryptography; import provider_core.controller; import nmrpeak_provider.provider_main' \
    && rm -rf /build

ARG SOURCE_REVISION
ARG IMAGE_INPUT_ID
RUN printf '%s\n' "$SOURCE_REVISION" | grep -Eq '^[0-9a-f]{40}$' \
    && printf '%s\n' "$IMAGE_INPUT_ID" | grep -Eq '^sha256:[0-9a-f]{64}$'
LABEL org.opencontainers.image.revision="$SOURCE_REVISION"
LABEL io.numpde.nmrpeak.image.input-id="$IMAGE_INPUT_ID"
LABEL io.numpde.nmrpeak.provider.contract-id="nmr.provider.http.v1"

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1

# Docker copies this private root into a fresh SDK lifetime volume.
RUN install -d -m 0700 -o 65532 -g 65532 /run/provider-lifetime
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-m", "nmrpeak_provider.provider_main"]
