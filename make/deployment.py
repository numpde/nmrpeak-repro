"""Select built Peak images and admit their installed science contracts."""

import argparse
import json
from pathlib import Path
import re
from typing import Any

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from make.bootstrap.acquisition.tools.work import latest_output


RUNNER_CONTRACTS = {
    'hf-runner': ('nmrpeak_hf_v1', 'nmrpeak.contribution.hf.v1'),
    'chf-runner': ('nmrpeak_chf_v1', 'nmrpeak.contribution.chf.v1'),
}


def compose_argv(root: Path, deployment: str) -> list[str]:
    """Select one checked deployment's topology and actual provider policy."""
    directory = root / 'deployments' / deployment

    if (re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) is None) or not directory.is_dir():
        raise ValueError(f'Cannot select {deployment=}: choose an existing deployment')

    return [
        'compose',
        '--project-directory',
        str(root),
        '--env-file',
        '/dev/null',
        '-f',
        str(root / 'compose/provider.yaml'),
        '-f',
        str(directory / 'compose.yaml'),
        '-f',
        str(directory / 'provider.yaml'),
    ]


def selected_services(rendered: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Use the provider's Compose dependencies as the runtime role set."""
    services = rendered['services']
    provider = services['provider']

    return {name: services[name] for name in ('provider', *provider.get('depends_on', {}))}


def select_images(
    root: Path,
    rendered: dict[str, Any],
    declarations: dict[str, Any],
    endpoint: str,
    inputs: Path
) -> None:
    """Bind every actual runtime tag to the exact successful build record."""

    profile_by_image = {
        item['image']: profile
        for (profile, item) in declarations['services'].items()
        if 'x-package' in item
    }

    expected_ids = {}
    services = selected_services(rendered)

    for (name, service) in services.items():
        try:
            profile = profile_by_image[service['image']]
        except KeyError as cause:
            raise ValueError(f'Cannot deploy {name}: its image is not a declared package target') from cause

        (_, record) = latest_output(root, 'build', endpoint, profile)
        images = record['images']

        if len(images) != 1:
            raise ValueError(f'Cannot deploy {name}: {profile=} must publish exactly one image')

        expected_ids[name] = images[0]['id']

    (inputs / 'provider-image-id').write_text(expected_ids['provider'] + '\n')
    (inputs / 'selected-images.json').write_text(json.dumps(expected_ids, sort_keys=True) + '\n')
    write_argv(inputs / 'images.argv', [service['image'] for service in services.values()])


def prepare_probes(rendered: dict[str, Any], inspected: list[dict[str, Any]], inputs: Path) -> None:
    """Require exact build outputs and run the existing offline role probes."""
    expected_ids = json.loads((inputs / 'selected-images.json').read_text())
    services = selected_services(rendered)

    if len(inspected) != len(expected_ids):
        raise ValueError('Cannot deploy Peak: the inspected image set differs from selected build outputs')

    for (name, image) in zip(expected_ids, inspected, strict=True):
        if image['id'] != expected_ids[name]:
            raise ValueError(f'Cannot deploy {name}: inspected image is not the selected published build output')

        if (image['os'] != 'linux') or (image['architecture'] != 'amd64'):
            raise ValueError(f'Cannot deploy {name}: selected image is not a Linux amd64 image')

        service = services[name]

        if name == 'provider':
            if image['labels'].get('io.numpde.nmrpeak.provider.contract-id') != 'nmr.provider.http.v1':
                raise ValueError('Cannot deploy provider: selected image lacks the NMRPeak HTTP product contract')

            mounts = [binding for binding in service.get('volumes', []) if binding['type'] == 'bind']

            service_probe(
                rendered,
                name,
                image,
                inputs / 'provider',
                [*service['command'], '--check-config'],
                mounts,
                environment_overrides={'NMRPEAK_IMAGE_ID': image['id']},
            )

            continue

        try:
            (runner_ref, contract_id) = RUNNER_CONTRACTS[name]
        except KeyError as cause:
            raise ValueError(f'Cannot deploy {name}: no NMRPeak runner contract is declared') from cause

        labels = image['labels']

        if (
            (labels.get('io.numpde.nmrpeak.runner.ref') != runner_ref) or
            (labels.get('io.numpde.nmrpeak.runner.contract-id') != contract_id) or
            (labels.get('io.numpde.nmrpeak.runner.target') != 'cpu-x86_64')
        ):
            raise ValueError(f'Cannot deploy {name}: selected image does not prove its expected native runner contract')

        # Exclude session state, but admit the deployment's named checkpoint
        # volume and all read-only configuration files to the installed check.
        mounts = [binding for binding in service.get('volumes', []) if binding['target'] != '/run/nmrpeak']

        service_probe(
            rendered,
            name,
            image,
            inputs / name,
            [
                '-P',
                '-B',
                '-c',
                'from nmrpeak_provider.nmrpeak_science import check_configuration; check_configuration()',
            ],
            mounts,
            entrypoint='python',
        )


def main() -> None:
    """Project only the fixed Peak deployment phases consumed by SDK shell."""
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='phase', required=True)
    compose = subcommands.add_parser('compose')

    compose.add_argument('root', type=Path)
    compose.add_argument('deployment')
    compose.add_argument('output', type=Path)
    select = subcommands.add_parser('select')

    select.add_argument('root', type=Path)
    select.add_argument('rendered', type=Path)
    select.add_argument('declarations', type=Path)
    select.add_argument('endpoint')
    select.add_argument('inputs', type=Path)
    probes = subcommands.add_parser('probes')

    probes.add_argument('rendered', type=Path)
    probes.add_argument('images', type=Path)
    probes.add_argument('inputs', type=Path)
    arguments = parser.parse_args()

    if arguments.phase == 'compose':
        write_argv(arguments.output, compose_argv(arguments.root, arguments.deployment))
    elif arguments.phase == 'select':
        select_images(
            arguments.root,
            json.loads(arguments.rendered.read_text()),
            json.loads(arguments.declarations.read_text()),
            arguments.endpoint,
            arguments.inputs,
        )
    else:
        images = [json.loads(line) for line in arguments.images.read_text().splitlines()]

        prepare_probes(json.loads(arguments.rendered.read_text()), images, arguments.inputs)


if __name__ == '__main__':
    main()
