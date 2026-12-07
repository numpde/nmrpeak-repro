# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM environment AS provider

LABEL io.numpde.nmrpeak.provider.contract-id="nmr.provider.http.v1"

WORKDIR /opt/provider
COPY pyproject.toml ./
COPY nmrpeak_provider/ nmrpeak_provider/
RUN --network=none python -m pip install --no-deps --no-build-isolation . \
    && python -P -c \
        'import cryptography; import provider_core.controller; import nmrpeak_provider.provider_main' \
    && install -d -m 0700 -o 65532 -g 65532 /run/provider-lifetime

ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONSAFEPATH=1 \
    PYTHONUNBUFFERED=1

USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["python", "-m", "nmrpeak_provider.provider_main"]
