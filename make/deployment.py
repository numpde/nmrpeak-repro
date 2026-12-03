"""Admit Peak's committed role inputs and mounted scientific configuration."""
import argparse
import json
from pathlib import Path
import re

from make.bootstrap.acquisition.tools.deployment import service_probe, write_argv
from repository_checks.nmrpeak_image_inputs import materialize_image_context

ROLES = ('provider', 'hf-runner', 'chf-runner')


def compose_argv(root, deployment):
    directory = root / 'deployments' / deployment
    if re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) is None or not directory.is_dir():
        raise ValueError(f'Cannot select {deployment=}: choose an existing deployment')
    return ['compose', '--project-directory', str(root), '--env-file', '/dev/null',
            '-f', str(root / 'compose/provider.yaml'), '-f', str(directory / 'compose.yaml'),
            '-f', str(directory / 'provider.yaml')]


def prepare(root, rendered, images, run, revision):
    for role, image in zip(ROLES, images, strict=True):
        runner = 'provider' if role == 'provider' else 'nmrpeak_' + role.removesuffix('-runner') + '_v1'
        context = run / 'inputs/image-context' / role
        context.mkdir(mode=0o700, parents=True)
        expected = {'io.numpde.nmrpeak.image.input-id': materialize_image_context(root, revision, context, runner)}
        if role == 'provider':
            expected['io.numpde.nmrpeak.provider.contract-id'] = 'nmr.provider.http.v1'
        else:
            expected.update({'io.numpde.nmrpeak.runner.ref': runner,
                             'io.numpde.nmrpeak.runner.contract-id': 'nmrpeak.contribution.' + role.removesuffix('-runner') + '.v1',
                             'io.numpde.nmrpeak.runner.target': 'cpu-x86_64'})
        labels = image['labels']
        for label, value in expected.items():
            observed = labels.get(label) if labels is not None else None
            if observed != value:
                raise RuntimeError(f'Cannot start {role}: selected image {image["id"]} has {label}={observed!r}; current inputs require {value!r}')
        if (image['os'], image['architecture']) != ('linux', 'amd64'):
            raise RuntimeError(f'Cannot start {role}: selected image {image["id"]} is not a Linux amd64 CPU image')
        service = rendered['services'][role]
        if role == 'provider':
            mounts = [binding for binding in service.get('volumes', []) if binding['type'] == 'bind']
            service_probe(rendered, role, image, run / 'inputs' / role,
                          [*service['command'], '--check-config'], mounts)
        else:
            # Runtime session state is absent; Compose still selects checkpoint
            # names and data files, admitted read-only by the shared probe owner.
            mounts = [binding for binding in service.get('volumes', []) if binding['target'] != '/run/nmrpeak']
            service_probe(rendered, role, image, run / 'inputs' / role,
                          ['-P', '-B', '-c', 'from nmrpeak_provider.nmrpeak_science import check_configuration; check_configuration()'],
                          mounts, entrypoint='python')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    compose = commands.add_parser('compose')
    compose.add_argument('root', type=Path)
    compose.add_argument('deployment')
    compose.add_argument('output', type=Path)
    refs = commands.add_parser('image-refs')
    refs.add_argument('rendered', type=Path)
    refs.add_argument('output', type=Path)
    prepare_parser = commands.add_parser('prepare')
    prepare_parser.add_argument('root', type=Path)
    prepare_parser.add_argument('rendered', type=Path)
    prepare_parser.add_argument('images', type=Path)
    prepare_parser.add_argument('run', type=Path)
    prepare_parser.add_argument('revision')
    args = parser.parse_args()
    if args.action == 'compose':
        write_argv(args.output, compose_argv(args.root, args.deployment))
        return
    rendered = json.loads(args.rendered.read_text())
    if args.action == 'image-refs':
        write_argv(args.output, [rendered['services'][role]['image'] for role in ROLES])
    else:
        images = [json.loads(line) for line in args.images.read_text().splitlines()]
        prepare(args.root, rendered, images, args.run, args.revision)


if __name__ == '__main__':
    main()
