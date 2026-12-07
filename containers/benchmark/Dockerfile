# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
FROM environment AS benchmark

WORKDIR /opt/nmrpeak
COPY --from=nmrpeak-upstream --chown=0:0 LICENSE requirements.txt ./
COPY --from=nmrpeak-upstream --chown=0:0 dict/ dict/
COPY --from=nmrpeak-upstream --chown=0:0 nmrpeak/ nmrpeak/
COPY --from=unicore-upstream --chown=0:0 LICENSE /opt/unicore/LICENSE
COPY --from=unicore-upstream --chown=0:0 unicore/ /opt/unicore/unicore/
COPY --chown=0:0 families/nmrpeak/bart-base/config.json bart-base/config.json
COPY --chown=0:0 families/nmrpeak/checkpoint_file.py \
    families/nmrpeak/runner_runtime.py \
    /opt/nmrpeak/families/nmrpeak/
COPY --chown=0:0 nmrpeak_provider/__init__.py \
    nmrpeak_provider/canonical_json.py \
    nmrpeak_provider/diagnostic_text.py \
    nmrpeak_provider/failure_message.py \
    nmrpeak_provider/hf_binding.py \
    nmrpeak_provider/nmrpeak_binding.py \
    nmrpeak_provider/product.py \
    nmrpeak_provider/product_decode.py \
    nmrpeak_provider/product_input.py \
    nmrpeak_provider/product_result.py \
    nmrpeak_provider/input_rejection.py \
    nmrpeak_provider/scientific_state.py \
    nmrpeak_provider/
COPY --chown=0:0 models/nmrpeak_hf_v1/runner/runtime.py models/nmrpeak_hf_v1/runner/

COPY --chown=0:0 models/nmrpeak_chf_v1/runner/runtime.py models/nmrpeak_chf_v1/runner/
COPY --chown=0:0 nmrpeak_provider/chf_binding.py nmrpeak_provider/
COPY --chown=0:0 benchmark_tools/ benchmark_tools/

COPY repository_checks/nmrpeak_source.py /tmp/nmrpeak_source.py
COPY families/nmrpeak/source-closure.paths \
    families/nmrpeak/source-closure.sha256 \
    families/nmrpeak/unicore-closure.paths \
    families/nmrpeak/unicore-closure.sha256 \
    /tmp/image-inputs/families/nmrpeak/
COPY families/nmrpeak/bart-base/config.json \
    families/nmrpeak/bart-base/source.json \
    /tmp/image-inputs/families/nmrpeak/bart-base/
RUN python -B /tmp/nmrpeak_source.py \
        --materialized /opt/nmrpeak \
        --declaration /tmp/image-inputs/families/nmrpeak/source-closure.paths \
        --manifest /tmp/image-inputs/families/nmrpeak/source-closure.sha256 \
    && python -B /tmp/nmrpeak_source.py \
        --materialized /opt/unicore \
        --declaration /tmp/image-inputs/families/nmrpeak/unicore-closure.paths \
        --manifest /tmp/image-inputs/families/nmrpeak/unicore-closure.sha256 \
    && PYTHONPATH=/tmp python -B -c \
        'from pathlib import Path; from nmrpeak_source import verify_bart_config; verify_bart_config(Path("/tmp/image-inputs"))' \
    && PYTHONPATH=/opt/nmrpeak:/opt/unicore python -B -c \
        'import nmrpeak; import unicore; from nmrpeak.data import TokenizedNmrDataset; from nmrpeak.models.spec_trans_mol import SpecTransMolModel' \
    && PYTHONPATH=/opt/nmrpeak:/opt/unicore python -B -m benchmark_tools.worker --help >/dev/null \
    && rm -r /tmp/image-inputs /tmp/nmrpeak_source.py \
    && test -z "$(find /opt/nmrpeak /opt/unicore -xdev ! -type d ! -type f -print -quit)" \
    && find /opt/nmrpeak /opt/unicore -xdev -type d -exec chmod 0555 {} + \
    && find /opt/nmrpeak /opt/unicore -xdev -type f -exec chmod 0444 {} +

LABEL io.numpde.nmrpeak.role="benchmark"
ENV HF_HUB_OFFLINE=1 HOME=/tmp MPLCONFIGDIR=/tmp/matplotlib \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/nmrpeak:/opt/unicore \
    PYTHONUNBUFFERED=1 TOKENIZERS_PARALLELISM=false TORCH_HOME=/tmp/torch \
    TRANSFORMERS_OFFLINE=1 WANDB_DISABLED=true WANDB_MODE=offline XDG_CACHE_HOME=/tmp/cache
USER 65532:65532
ENTRYPOINT ["python", "-m", "benchmark_tools.worker"]
