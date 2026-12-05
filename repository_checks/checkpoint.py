"""Admit Peak's persistent checkpoint identities and scientific volume markers."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
from typing import Any
import zipfile

from make.bootstrap.acquisition.acquisition_tool.context import open_regular_file, read_regular_file
from nmrpeak_provider.canonical_json import canonical_json_bytes

from repository_checks.checkpoint_release import (
    CheckpointRelease,
    CheckpointReleaseSpec,
    checkpoint_member,
    require_release_name,
    verify_release_bytes,
)

from repository_checks.nmrpeak_source import read_nmrpeak_source_revision

OWNER_LABEL = 'io.github.numpde.nmrpeak.owner'
SCHEMA_LABEL = 'io.github.numpde.nmrpeak.schema'
RUNNER_LABEL = 'io.github.numpde.nmrpeak.runner'
CHECKPOINT_LABEL = 'io.github.numpde.nmrpeak.checkpoint'
NONCE_LABEL = 'io.github.numpde.nmrpeak.operation'
OWNER_LABEL_VALUE = 'github.com/numpde/nmrpeak-repro'
IMPORTER_SCRIPT = 'docker/checkpoint_volume.py'


class CheckpointOperationRejected(RuntimeError):
    """The selected volume does not prove Peak's checkpoint ownership."""


@dataclass(frozen=True, slots=True, kw_only=True)
class CheckpointVolume:
    """The persistent asset identity inspected from the selected engine."""

    name: str
    checkpoint_sha256: str
    operation_nonce: str


@dataclass(frozen=True, slots=True, kw_only=True)
class CheckpointImportSpec:
    """Scientific release and persistent namespace owned by one product lane."""

    lane_name: str
    release_directory: Path
    volume_schema_id: str
    volume_prefix: str
    release: CheckpointReleaseSpec


def checkpoint_volume_name(checkpoint_spec: CheckpointImportSpec, checkpoint_sha256: str) -> str:
    """Derive the complete persistent name from the admitted checkpoint bytes."""

    if not (isinstance(checkpoint_sha256, str) and re.fullmatch(r'sha256:[0-9a-f]{64}', checkpoint_sha256)):
        raise CheckpointOperationRejected('Cannot select a checkpoint volume: an exact SHA-256 identity is required')

    return checkpoint_spec.volume_prefix + checkpoint_sha256.removeprefix('sha256:')


def require_volume_name(checkpoint_spec: CheckpointImportSpec, volume_name: str) -> None:
    """Keep recovery within this lane's full digest-derived namespace."""

    if not (
        isinstance(volume_name, str) and
        re.fullmatch(re.escape(checkpoint_spec.volume_prefix) + r'[0-9a-f]{64}', volume_name)
    ):
        raise CheckpointOperationRejected('Cannot recover a checkpoint volume: select its full lane-owned digest name')


def volume_labels(checkpoint_spec: CheckpointImportSpec, checkpoint_volume: CheckpointVolume) -> dict[str, str]:
    """Keep asset ownership distinct from the temporary worker's operation label."""

    return {
        OWNER_LABEL: OWNER_LABEL_VALUE,
        SCHEMA_LABEL: checkpoint_spec.volume_schema_id,
        RUNNER_LABEL: checkpoint_spec.release.runner_ref,
        CHECKPOINT_LABEL: checkpoint_volume.checkpoint_sha256,
        NONCE_LABEL: checkpoint_volume.operation_nonce,
    }


def admit_volume(
    *,
    checkpoint_spec: CheckpointImportSpec,
    observed_volume: dict[str, Any],
    requested_name: str
) -> CheckpointVolume:
    """Require the exact driver, lane, checksum, and original import nonce."""
    require_volume_name(checkpoint_spec, requested_name)

    if not ((observed_volume['Name'] == requested_name) and (observed_volume['Driver'] == 'local')):
        raise CheckpointOperationRejected('Cannot use a checkpoint volume: its name or local driver differs from the requested asset')

    observed_labels = observed_volume['Labels']

    if not (
        isinstance(observed_labels, dict) and
        all(
            (isinstance(label_name, str) and isinstance(label_value, str))
            for (label_name, label_value) in observed_labels.items()
        )
    ):
        raise CheckpointOperationRejected('Cannot use a checkpoint volume: its ownership labels are not string-valued facts')

    checkpoint_sha256 = observed_labels.get(CHECKPOINT_LABEL)
    operation_nonce = observed_labels.get(NONCE_LABEL)

    if not (
        (checkpoint_volume_name(checkpoint_spec, checkpoint_sha256) == requested_name) and
        isinstance(operation_nonce, str) and
        re.fullmatch(r'[0-9a-f]{32}', operation_nonce)
    ):
        raise CheckpointOperationRejected('Cannot use a checkpoint volume: its checksum or import nonce is not a complete identity')

    checkpoint_volume = CheckpointVolume(
        name=requested_name,
        checkpoint_sha256=checkpoint_sha256,
        operation_nonce=operation_nonce
    )

    if not (observed_labels == volume_labels(checkpoint_spec, checkpoint_volume)):
        raise CheckpointOperationRejected('Cannot use a checkpoint volume: its ownership labels differ from the selected scientific lane')

    return checkpoint_volume


def volume_marker(
    checkpoint_spec: CheckpointImportSpec,
    checkpoint_volume: CheckpointVolume,
    release: CheckpointRelease
) -> bytes:
    """Bind the admitted bytes to this lane and original volume creation."""

    return canonical_json_bytes(
        {
            'schema_id': checkpoint_spec.volume_schema_id,
            'volume_name': checkpoint_volume.name,
            'runner_ref': checkpoint_spec.release.runner_ref,
            'archive_member': checkpoint_spec.release.archive_member,
            'checkpoint_bytes': release.checkpoint_bytes,
            'checkpoint_sha256': release.checkpoint_sha256,
            'operation_nonce': checkpoint_volume.operation_nonce,
        }
    )


def admit_release(
    *,
    checkpoint_spec: CheckpointImportSpec,
    source_root: Path,
    archive: Path,
    release_name: str
) -> CheckpointRelease:
    """Bind captured release/source declarations to the actual archive member."""
    require_release_name(checkpoint_spec.release, release_name)
    (declaration, _) = read_regular_file(source_root / checkpoint_spec.release_directory / (release_name + '.json'))
    source_revision = read_nmrpeak_source_revision(source_root / 'families/nmrpeak/source-closure.paths')

    return verify_release_bytes(
        checkpoint_spec.release,
        declaration,
        archive,
        expected_release_name=release_name,
        expected_source_revision=source_revision,
    )


def prepare_checkpoint_member(
    *,
    checkpoint_spec: CheckpointImportSpec,
    archive: Path,
    release: CheckpointRelease,
    retained_member: Path
) -> None:
    """Retain exact bounded scientific input before any volume worker borrows it."""
    checkpoint_digest = sha256()
    checkpoint_bytes = 0

    with open_regular_file(archive) as archive_stream, zipfile.ZipFile(archive_stream) as bundle:
        selected_member = checkpoint_member(checkpoint_spec.release, bundle)

        with bundle.open(selected_member) as source_stream, retained_member.open('xb') as checkpoint_stream:
            os.fchmod(checkpoint_stream.fileno(), 0o600)

            while checkpoint_chunk := source_stream.read(8 * 1024 * 1024):
                checkpoint_bytes += len(checkpoint_chunk)

                if not (checkpoint_bytes <= release.checkpoint_bytes):
                    raise CheckpointOperationRejected('Cannot retain checkpoint input: archive member exceeds its admitted byte count')

                checkpoint_digest.update(checkpoint_chunk)
                checkpoint_stream.write(checkpoint_chunk)

            checkpoint_stream.flush()
            os.fsync(checkpoint_stream.fileno())

    if not (
        (checkpoint_bytes == release.checkpoint_bytes) and
        (('sha256:' + checkpoint_digest.hexdigest()) == release.checkpoint_sha256)
    ):
        raise CheckpointOperationRejected('Cannot retain checkpoint input: decoded bytes differ from the scientific release')
