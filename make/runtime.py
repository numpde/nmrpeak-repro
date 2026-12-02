"""Run NMRPeak deployments with the shared Compose lifecycle."""

import argparse
from contextlib import contextmanager
from datetime import datetime, UTC
from tempfile import TemporaryDirectory
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from repository_checks.nmrpeak_image_inputs import materialize_image_context


class Runtime:
    def __init__(self, host, deployment):
        if not host:
            raise ValueError('Select a local Docker host socket explicitly for runtime operations')

        self.environment = {
            key: value
            for (key, value) in os.environ.items()
            if
            not key.startswith(('COMPOSE_', 'BUILDX_')) and
            (key not in ('DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'))
        }

        self.docker = ['docker', '--host', host]
        self.deployment = deployment
        self.directory = ROOT / 'deployments' / deployment

        if deployment and (not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', deployment) or not self.directory.is_dir()):
            raise ValueError(f'Cannot select DEPLOYMENT={deployment!r}: choose an existing deployments directory')

    def run(self, command, **kwargs):
        try:
            return subprocess.run(command, cwd=ROOT, env=self.environment, check=True, **kwargs)
        except subprocess.CalledProcessError as error:
            if error.stderr:
                print(error.stderr, file=sys.stderr, end='')

            raise

    def compose(self):
        if not self.deployment:
            raise ValueError('Select DEPLOYMENT explicitly for Compose operations')

        # Execution targets extend the native recipe; Hello-only has no worker.
        command = self.docker + [
            'compose',
            '--project-directory',
            str(ROOT),
            '--env-file',
            '/dev/null',
            '-f',
            str(ROOT / 'compose/provider.yaml'),
            '-f',
            str(self.directory / 'compose.yaml'),
            '-f',
            str(self.directory / 'provider.yaml'),
        ]

        return command

    def config(self):
        return json.loads(
            self.run(self.compose() + ['config', '--format', 'json'], capture_output=True, text=True).stdout
        )

    def containers(self, plan):
        identifiers = self.run(
            self.compose() + ['ps', '--all', '--quiet'],
            capture_output=True,
            text=True
        ).stdout.split()

        if not identifiers:
            return []

        containers = json.loads(
            self.run(self.docker + ['container', 'inspect', *identifiers], capture_output=True, text=True).stdout
        )

        for container in containers:
            labels = container['Config']['Labels']

            if (
                (labels.get('com.docker.compose.project.working_dir') != str(ROOT)) or
                (
                    labels.get('com.docker.compose.project') != plan['name']
                )
            ):
                raise ValueError(f'Cannot change {plan["name"]!r}: container {container["Id"]} belongs to another checkout or project')

        return containers

    @contextmanager
    def lifecycle(self):
        # Share the existing image owner's directory lease. Builders take it
        # shared; this exclusive lease keeps inspected tags stable through up.
        descriptor = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)

        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError(
                    'Cannot change NMRPeak: image build, deployment or retirement is active; retry after it finishes'
                ) from error

            yield
        finally:
            os.close(descriptor)

    def up(self):
        with self.lifecycle():
            self._up()

    def _up(self):
        plan = self.config()
        command = self.compose()
        containers = self.containers(plan)

        providers = [
            container['Id']
            for container in containers
            if container['Config']['Labels'].get('com.docker.compose.service') == 'provider'
        ]

        if len(providers) > 1:
            raise ValueError('Cannot replace the workers: more than one provider owns the selected deployment')

        if (not providers) and containers:
            raise RuntimeError('Cannot replace workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')

        roles = ('provider', 'hf-runner', 'chf-runner')

        images = json.loads(
            self.run(
                self.docker + ['image', 'inspect', *[
                    plan['services'][role]['image']
                    for role in roles
                ]],
                capture_output=True,
                text=True,
            ).stdout
        )

        revision = self.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()

        # Use the producer's exact committed-input projection, not unrelated
        # checkout history. This host-only scratch is never granted to a worker.
        scratch_root = ROOT / 'tmp'
        scratch_root.mkdir(exist_ok=True)
        prefix = datetime.now(UTC).strftime('%Y%m%d-%H%M%S-%f_image-admission.tmp-')
        with TemporaryDirectory(prefix=prefix, dir=scratch_root) as temporary:
            for role, image in zip(roles, images, strict=True):
                runner = 'provider' if role == 'provider' else 'nmrpeak_' + role.removesuffix('-runner') + '_v1'
                context = Path(temporary) / runner
                context.mkdir()
                expected = {
                    'io.numpde.nmrpeak.image.input-id': materialize_image_context(ROOT, revision, context, runner),
                }
                if role == 'provider':
                    expected['io.numpde.nmrpeak.provider.contract-id'] = 'nmr.provider.http.v1'
                else:
                    expected.update({
                        'io.numpde.nmrpeak.runner.ref': runner,
                        'io.numpde.nmrpeak.runner.contract-id': 'nmrpeak.contribution.' + role.removesuffix('-runner') + '.v1',
                        'io.numpde.nmrpeak.runner.target': 'cpu-x86_64',
                    })
                labels = image['Config']['Labels']
                for label, value in expected.items():
                    if labels.get(label) != value:
                        raise RuntimeError(f'Cannot start {role}: selected image {image["Id"]} has {label}={labels.get(label)!r}; current inputs require {value!r}')
                if (image['Os'], image['Architecture']) != ('linux', 'amd64'):
                    raise RuntimeError(f'Cannot start {role}: selected image {image["Id"]} is not a Linux amd64 CPU image')

        # The exact selected image and mounts admit the real signer, endpoint
        # directory, API trust and service policy before any stop.
        self.run(
            command
            + ['run', '--rm', '--no-deps', '-T', 'provider', *plan['services']['provider']['command'], '--check-config']
        )

        for role in ('hf-runner', 'chf-runner'):
            # Use the original native verifier against each exact mounted volume
            # before stopping the incumbent; this hashes bytes without model load.
            self.run(
                command
                + [
                    'run',
                    '--rm',
                    '--no-deps',
                    '-T',
                    '--entrypoint',
                    'python',
                    role,
                    '-P',
                    '-B',
                    '-c',
                    'from nmrpeak_provider.nmrpeak_science import check_configuration; check_configuration()',
                ]
            )

        if providers:
            provider = providers[0]

            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])

            state = json.loads(
                self.run(
                    self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider],
                    capture_output=True,
                    text=True,
                ).stdout
            )

            if state['Running'] or (state['ExitCode'] != 0):
                raise RuntimeError(f'Cannot replace the workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')

        try:
            self.run(command + ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '150'])
        except subprocess.CalledProcessError as error:
            error.add_note(
                'Startup did not confirm readiness. The old provider may already be retired and replacement services may exist. Use make status and make logs with the same DEPLOYMENT/DOCKER_CONTEXT; preserve volumes and resolve the reported failure before retrying up. No rollback was attempted.'
            )

            raise

    def down(self):
        with self.lifecycle():
            self._down()

    def _down(self):
        command = self.compose()
        containers = self.containers(self.config())

        providers = [
            container['Id']
            for container in containers
            if container['Config']['Labels'].get('com.docker.compose.service') == 'provider'
        ]

        if len(providers) > 1:
            raise ValueError('Cannot stop NMRPeak: more than one provider owns the selected deployment')

        if (not providers) and containers:
            raise RuntimeError('Cannot stop NMRPeak workers: the provider is absent, so SDK retirement is unconfirmed; inspect the retained services')

        for provider in providers:
            self.run(self.docker + ['stop', '--signal', 'SIGTERM', '--timeout', '-1', provider])

            state = json.loads(
                self.run(
                    self.docker + ['container', 'inspect', '--format', '{{json .State}}', provider],
                    capture_output=True,
                    text=True,
                ).stdout
            )

            if state['Running'] or (state['ExitCode'] != 0):
                raise RuntimeError(f'Cannot stop workers: provider {provider} did not confirm SDK retirement; {state["ExitCode"]=}')

        self.run(command + ['down'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('action', choices=('up', 'down', 'config', 'status', 'logs'))
    parser.add_argument('--host', required=True)
    parser.add_argument('--deployment', required=True)
    options = parser.parse_args()
    runtime = Runtime(options.host, options.deployment)

    if options.action == 'config':
        print(json.dumps(runtime.config(), indent=2))
    elif options.action == 'status':
        runtime.run(runtime.compose() + ['ps', '--all'])
    elif options.action == 'logs':
        runtime.run(runtime.compose() + ['logs', '--follow', '--tail', '100'])
    else:
        getattr(runtime, options.action)()


if __name__ == '__main__':
    main()
