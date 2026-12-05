"""Project Peak checkpoint identities and fixed scientific import phases."""

import base64
from dataclasses import asdict
from pathlib import Path
import secrets
import sys

from make.bootstrap.acquisition.acquisition_tool.context import materialize_git, read_regular_file
from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from make.bootstrap.acquisition.tools.work import read_record, write_record

from repository_checks.checkpoint import (
    IMPORTER_SCRIPT,
    CheckpointVolume,
    CheckpointImportSpec,
    admit_release,
    admit_volume,
    checkpoint_volume_name,
    prepare_checkpoint_member,
    require_volume_name,
    volume_labels,
    volume_marker,
)

from repository_checks.checkpoint_release import CheckpointRelease, parse_release_bytes, require_release_name
from repository_checks.chf_checkpoint import CHF_CHECKPOINT_SPEC
from repository_checks.hf_checkpoint import HF_CHECKPOINT_SPEC
from repository_checks.nmrpeak_source import read_nmrpeak_source_revision


def selected_specification(checkpoint_selection: str, *, selecting_recovery: bool) -> CheckpointImportSpec:
    """The product has two distinct scientific namespaces, never a build roster."""

    for checkpoint_spec in (HF_CHECKPOINT_SPEC, CHF_CHECKPOINT_SPEC):
        if (
            checkpoint_selection.startswith(checkpoint_spec.volume_prefix)
            if selecting_recovery
            else checkpoint_selection == checkpoint_spec.release.runner_ref
        ):
            return checkpoint_spec

    raise ValueError('Cannot select a checkpoint: choose the HF or CHF scientific lane')


def resource_name(
    *,
    repository_root: Path,
    checkpoint_action: str,
    checkpoint_selection: str,
    release_or_confirmation: str
) -> str:
    """Select the resource before taking its shared cross-checkout lease."""
    checkpoint_spec = selected_specification(checkpoint_selection, selecting_recovery=(checkpoint_action == 'recover'))

    if checkpoint_action == 'recover':
        require_volume_name(checkpoint_spec, checkpoint_selection)

        if not (release_or_confirmation == checkpoint_selection):
            raise ValueError('Cannot recover a checkpoint: confirmation must equal its full volume name')

        return checkpoint_selection

    require_release_name(checkpoint_spec.release, release_or_confirmation)

    (release_declaration, _) = read_regular_file(
        repository_root / checkpoint_spec.release_directory / (release_or_confirmation + '.json')
    )

    checkpoint_release = parse_release_bytes(
        checkpoint_spec.release,
        release_declaration,
        expected_release_name=release_or_confirmation,
        expected_source_revision=read_nmrpeak_source_revision(
            repository_root / 'families/nmrpeak/source-closure.paths'
        ),
    )

    return checkpoint_volume_name(checkpoint_spec, checkpoint_release.checkpoint_sha256)


def prepare(
    *,
    repository_root: Path,
    operation_run: Path,
    checkpoint_action: str,
    checkpoint_selection: str,
    release_or_confirmation: str,
    weights_archive: Path | None,
    leased_volume: str,
    source_revision: str,
) -> None:
    """Capture committed scientific facts before any engine mutation."""
    checkpoint_spec = selected_specification(checkpoint_selection, selecting_recovery=(checkpoint_action == 'recover'))
    scientific_sources = [IMPORTER_SCRIPT]

    if checkpoint_action == 'import':
        require_release_name(checkpoint_spec.release, release_or_confirmation)

        scientific_sources += [
            str(checkpoint_spec.release_directory / (release_or_confirmation + '.json')),
            'families/nmrpeak/source-closure.paths',
        ]

    captured_source = operation_run / 'inputs/checkpoint-source'

    materialize_git(
        repository_root=repository_root,
        source_revision=source_revision,
        capture_directory=captured_source,
        source_selectors=scientific_sources,
    )

    checkpoint_plan = {
        'operation': checkpoint_action,
        'runner_ref': checkpoint_spec.release.runner_ref,
        'volume_name': leased_volume,
        'new_nonce': secrets.token_hex(16),
        'state': 'planned',
    }

    if checkpoint_action == 'import':
        if not (weights_archive is not None):
            raise ValueError('Cannot import a checkpoint without the declared archive')

        checkpoint_release = admit_release(
            checkpoint_spec=checkpoint_spec,
            source_root=captured_source,
            archive=weights_archive,
            release_name=release_or_confirmation,
        )

        if not (checkpoint_volume_name(checkpoint_spec, checkpoint_release.checkpoint_sha256) == leased_volume):
            raise ValueError('Cannot import a checkpoint: its committed release changed after resource selection')

        checkpoint_plan['release'] = asdict(checkpoint_release)
        checkpoint_plan['archive'] = str(weights_archive)

        planned_volume = CheckpointVolume(
            name=leased_volume,
            checkpoint_sha256=checkpoint_release.checkpoint_sha256,
            operation_nonce=checkpoint_plan['new_nonce'],
        )

        create_arguments = ['volume', 'create', '--driver', 'local']

        for (label_name, label_value) in sorted(volume_labels(checkpoint_spec, planned_volume).items()):
            create_arguments += ['--label', label_name + '=' + label_value]

        write_argv(operation_run / 'inputs/create.argv', create_arguments + [leased_volume])
    else:
        require_volume_name(checkpoint_spec, leased_volume)

        if not (release_or_confirmation == leased_volume):
            raise ValueError('Cannot recover a checkpoint: confirmation differs from its full volume name')

    write_record(operation_run / 'checkpoint.json', checkpoint_plan)


def retain_member(operation_run: Path) -> None:
    """Capture decoded bytes only for an actual new-volume import."""
    checkpoint_plan = read_record(operation_run / 'checkpoint.json')
    checkpoint_spec = selected_specification(checkpoint_plan['runner_ref'], selecting_recovery=False)

    prepare_checkpoint_member(
        checkpoint_spec=checkpoint_spec,
        archive=Path(checkpoint_plan['archive']),
        release=CheckpointRelease(**checkpoint_plan['release']),
        retained_member=operation_run / 'inputs/checkpoint.pt',
    )


def inspect_volume(operation_run: Path, *, newly_created_volume: bool) -> None:
    """Admit actual engine labels without adopting a foreign creation attempt."""
    checkpoint_plan = read_record(operation_run / 'checkpoint.json')
    checkpoint_spec = selected_specification(checkpoint_plan['runner_ref'], selecting_recovery=False)
    observed_volume = read_record(operation_run / 'inputs/volume-observed.json')

    checkpoint_volume = admit_volume(
        checkpoint_spec=checkpoint_spec,
        observed_volume=observed_volume,
        requested_name=checkpoint_plan['volume_name']
    )

    if not ((not newly_created_volume) or (checkpoint_volume.operation_nonce == checkpoint_plan['new_nonce'])):
        raise ValueError('Cannot populate a checkpoint volume: another creation nonce owns its name')

    if not (
        (checkpoint_plan['operation'] != 'import') or
        (checkpoint_volume.checkpoint_sha256 == checkpoint_plan['release']['checkpoint_sha256'])
    ):
        raise ValueError('Cannot use a checkpoint volume: its checksum differs from the selected release')

    previous_identity = operation_run / 'inputs/volume.json'

    if not ((not previous_identity.exists()) or (read_record(previous_identity) == asdict(checkpoint_volume))):
        raise ValueError('Cannot modify a checkpoint volume: its original ownership identity changed')

    write_record(previous_identity, asdict(checkpoint_volume))
    checkpoint_plan['volume'] = asdict(checkpoint_volume)
    checkpoint_plan['state'] = 'present'

    write_record(operation_run / 'checkpoint.json', checkpoint_plan)


def worker(operation_run: Path, helper_action: str) -> None:
    """The common projector owns grants; the product owns marker and byte facts."""
    checkpoint_plan = read_record(operation_run / 'checkpoint.json')
    checkpoint_spec = selected_specification(checkpoint_plan['runner_ref'], selecting_recovery=False)
    checkpoint_volume = CheckpointVolume(**read_record(operation_run / 'inputs/volume.json'))
    inspected_image = read_record(operation_run / 'inputs/test-image.json')
    helper_arguments = ['/tool/checkpoint_volume.py', helper_action]

    if helper_action != 'recoverable':
        checkpoint_release = CheckpointRelease(**checkpoint_plan['release'])

        helper_arguments += [
            '--checkpoint-bytes',
            str(checkpoint_release.checkpoint_bytes),
            '--checkpoint-sha256',
            checkpoint_release.checkpoint_sha256,
            '--marker-base64',
            base64.b64encode(volume_marker(checkpoint_spec, checkpoint_volume, checkpoint_release)).decode('ascii'),
        ]

    checkpoint_mount = {
        'type': 'volume',
        'source': 'checkpoint',
        'target': '/volume',
        'read_only': helper_action != 'populate',
        'volume': {'nocopy': True},
    }

    helper_mount = {
        'type': 'bind',
        'source': str(operation_run / 'inputs/checkpoint-source' / IMPORTER_SCRIPT),
        'target': '/tool/checkpoint_volume.py',
        'read_only': True,
        'bind': {'create_host_path': False},
    }

    helper_service = {
        'image': inspected_image['id'],
        'user': '0:0',
        'network_mode': 'none',
        'read_only': True,
        'cap_drop': ['ALL'],
        'security_opt': ['no-new-privileges:true'],
        'pids_limit': 32,
        'mem_limit': '256m',
        'memswap_limit': '256m',
        'cpus': '1.0',
        'volumes': [checkpoint_mount, helper_mount],
    }

    service_probe(
        {
            'services': {'checkpoint': helper_service},
            'volumes': {'checkpoint': {'external': True, 'name': checkpoint_volume.name}},
        },
        'checkpoint',
        inspected_image,
        operation_run / 'inputs/worker',
        helper_arguments,
        helper_service['volumes'],
        entrypoint='python',
        readonly_mounts=False,
    )


def complete(operation_run: Path, checkpoint_state: str) -> None:
    """Publish only the asset fact proved by the completed domain phase."""
    checkpoint_plan = read_record(operation_run / 'checkpoint.json')
    checkpoint_plan['state'] = checkpoint_state
    checkpoint_plan['volume'] = read_record(operation_run / 'inputs/volume.json')

    write_record(operation_run / 'checkpoint.json', checkpoint_plan)


def main() -> None:
    """Project the checkpoint recipe's fixed phase arguments."""

    match sys.argv[1:]:
        case ['runners']:
            print(HF_CHECKPOINT_SPEC.release.runner_ref, CHF_CHECKPOINT_SPEC.release.runner_ref)
        case ['key', checkpoint_action, repository_directory, checkpoint_selection, release_or_confirmation]:
            print(
                resource_name(
                    repository_root=Path(repository_directory),
                    checkpoint_action=checkpoint_action,
                    checkpoint_selection=checkpoint_selection,
                    release_or_confirmation=release_or_confirmation,
                )
            )
        case [
            'prepare',
            checkpoint_action,
            repository_directory,
            operation_directory,
            checkpoint_selection,
            release_or_confirmation,
            weights_archive,
            leased_volume,
            source_revision,
        ]:
            prepare(
                repository_root=Path(repository_directory),
                operation_run=Path(operation_directory),
                checkpoint_action=checkpoint_action,
                checkpoint_selection=checkpoint_selection,
                release_or_confirmation=release_or_confirmation,
                weights_archive=Path(weights_archive) if checkpoint_action == 'import' else None,
                leased_volume=leased_volume,
                source_revision=source_revision,
            )
        case ['member', operation_directory]:
            retain_member(Path(operation_directory))
        case ['inspect', operation_directory, volume_origin]:
            inspect_volume(Path(operation_directory), newly_created_volume=(volume_origin == 'created'))
        case ['worker', operation_directory, helper_action]:
            worker(Path(operation_directory), helper_action)
        case ['complete', operation_directory, checkpoint_state]:
            complete(Path(operation_directory), checkpoint_state)
        case _:
            raise ValueError('Cannot run checkpoint phase: arguments do not name a fixed scientific import or recovery phase')


if __name__ == '__main__':
    main()
