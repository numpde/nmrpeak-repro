"""Run only owned local qualification resources; never attach live provider state."""

import argparse
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import time
import zipfile

OWNER_LABEL = 'io.numpde.nmrpeak.scientific-test-owner'
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')


class LocalServiceQualification:
    def __init__(self, args):
        self.repo = Path(__file__).resolve().parents[1]
        if os.getuid() in (0, 65532):
            raise ValueError('Run qualification as the nonroot checkout owner, distinct from provider UID65532')
        engine = os.environ.get('NMRPEAK_DOCKER_HOST', '')
        if not re.fullmatch(r'unix:///[^\s]+', engine):
            raise ValueError('Run through Make with an explicitly selected local Docker context')
        self.docker = ['docker', '--host', engine]
        self._stop_requested = self._containing = False
        engine_directory = Path(engine.removeprefix('unix://')).parent.resolve(strict=True)
        self._engine_lock = os.open(engine_directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        fcntl.flock(self._engine_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.probe_number = 0
        self.owner = 'nmrpeak-sdk-service-' + secrets.token_hex(6)
        self.output = args.output.absolute()
        if self.output.parent.resolve() != self.output.parent or not self.output.parent.is_dir():
            raise ValueError('Qualification output requires an existing physical parent directory')
        self.output.mkdir(mode=0o700)
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(('DOCKER_', 'COMPOSE_', 'NMRPEAK_'))}
        self.env.update({'SCIENTIFIC_TEST_OWNER': self.owner,
                         'SCIENTIFIC_TEST_PROVIDER_REF': 'provider:' + self.owner,
                         'IMAGE_PLATFORM': 'linux/amd64',
                         'PROVIDER_RUNTIME_DIRECTORY': '/not-mounted',
                         'FROZEN_GENERATION_PATH': '/not-mounted',
                         'PROVIDER_IDENTITY_LOCK_VOLUME': self.owner + '-identity',
                         'PROVIDER_JOURNAL_VOLUME': self.owner + '-journal'})
        records = json.loads(args.images.read_text())
        if type(records) is not dict or set(records) != {'parent', 'hf', 'chf'}:
            raise ValueError('Installation receipt must select exactly parent, HF and CHF')
        revisions, wheel_hashes = set(), set()
        selection = {'schema_id': 'nmrpeak.scientific_service_test.v1'}
        for role, field in (('parent', 'PROVIDER_IMAGE_REF'), ('hf', 'HF_RUNNER_IMAGE_REF'), ('chf', 'CHF_RUNNER_IMAGE_REF')):
            record = records[role]
            image = record['image_id']
            if not DIGEST.fullmatch(image):
                raise ValueError('Image receipt requires immutable image IDs')
            inspected, = self.engine_json('image', 'inspect', image)
            if inspected['Config'].get('Volumes'):
                raise ValueError('Qualification images must not create implicit probe volumes')
            if inspected['Id'] != image or inspected['Config']['Labels'] != record['labels']:
                raise ValueError('Actual image does not match the selected installation receipt')
            revisions.add(inspected['Config']['Labels']['org.opencontainers.image.revision'])
            wheel_hashes.add(record['sdk']['wheel_sha256'])
            self.env[field] = image
            if role != 'parent':
                release = json.loads((self.repo / f'models/nmrpeak_{role}_v1/releases/nmrpeak-zenodo-19122815-{role}.json').read_text())
                checkpoint = release['checkpoint']['sha256']
                if not DIGEST.fullmatch(checkpoint):
                    raise ValueError('Checkpoint release digest is invalid')
                volume = f'nmrpeak-{role}-checkpoint-' + checkpoint.removeprefix('sha256:')
                self.engine_json('volume', 'inspect', volume)
                self.env[role.upper() + '_CHECKPOINT_VOLUME'] = volume
                selection[role] = {'checkpoint': checkpoint, 'source_closure': release['source_closure_sha256'],
                    'decode_policy': release['decode_policy_id'], 'input_id': inspected['Config']['Labels']['io.numpde.nmrpeak.image.input-id']}
        pinned = re.search(r'--hash=sha256:([0-9a-f]{64})', (self.repo / 'dependencies/provider-core-source.txt').read_text()).group(1)
        if len(revisions) != 1 or wheel_hashes != {pinned}:
            raise ValueError('Parent and children must identify one coherent source/installed SDK candidate')
        self.refuse_existing_qualification()
        self.installation_records, self.pinned_wheel = records, pinned
        fixture, = self.engine_json('image', 'inspect', args.fixture_image)
        self.env['NMRPEAK_TEST_IMAGE'] = fixture['Id']
        snapshot = self.output / 'source'
        materialize = subprocess.run([sys.executable, '-P', str(self.repo / 'repository_checks/test_snapshot.py'),
                                     str(self.repo), str(snapshot)], check=True, capture_output=True, text=True)
        self.env['SCIENTIFIC_TEST_SNAPSHOT'] = str(snapshot)
        selected = self.output / 'selection.json'
        selected.write_text(json.dumps(selection, sort_keys=True) + '\n'); selected.chmod(0o444)
        self.env['SCIENTIFIC_TEST_SELECTION'] = str(selected)
        self.compose = [*self.docker, 'compose', '--env-file', '/dev/null', '-p', self.owner,
            '-f', str(self.repo / 'compose/provider.yml'), '-f', str(self.repo / 'compose/scientific-service-test.yml')]
        self.write('identity.json', {'project': self.owner, 'image_source_revisions': sorted(revisions),
            'snapshot': materialize.stdout.strip(), 'engine': engine})

    def refuse_existing_qualification(self):
        existing = self.run_command([*self.docker, 'ps', '--all', '--quiet', '--filter', 'label=' + OWNER_LABEL])
        if existing.stdout.strip():
            raise RuntimeError('An earlier qualification still owns resources; inspect it before creating another run')

    def verify_installations(self, records, pinned):
        if os.environ.get('NMRPEAK_WHEELHOUSE_INPUT_ORIGIN') != 'command line':
            raise ValueError('Select WHEELHOUSE on the Make command line')
        declaration = (self.repo / 'dependencies/provider-core-source.txt').read_text()
        filename = re.search(r'file:///wheelhouse/([A-Za-z0-9_.-]+\.whl)', declaration).group(1)
        wheel = Path(os.environ['NMRPEAK_WHEELHOUSE_INPUT']) / filename
        if sha256(wheel.read_bytes()).hexdigest() != pinned:
            raise ValueError('Selected installed SDK wheel does not match the source pin')
        with zipfile.ZipFile(wheel) as archive:
            expected_sdk = {name: sha256(archive.read(name)).hexdigest() for name in archive.namelist()
                            if name.startswith('provider_core/') and not name.endswith('/')}
        probe = (self.repo / 'tests/installed/image_inventory.py').read_text()
        for role, record in records.items():
            result = self.probe(record['image_id'], ['-P', '-B', '-c', probe, role])
            installed = json.loads(result.stdout)
            if (installed['sdk_members'] != expected_sdk
                    or installed['sdk_archive']['archive_info']['hashes']['sha256'] != pinned):
                raise AssertionError('Actual installed SDK members differ from the pinned wheel')
            manifest = ('containers/provider/image-inputs.txt' if role == 'parent' else
                        f'models/nmrpeak_{role}_v1/runner/image-inputs.txt')
            source = self.run_command(['git', '-C', str(self.repo), 'show',
                record['labels']['org.opencontainers.image.revision'] + ':' + manifest]).stdout.splitlines()
            expected = {name for name in source
                        if name.startswith(('nmrpeak_provider/', 'families/nmrpeak/', 'models/'))
                        and Path(name).suffix in ('.py', '.toml', '.md')}
            if set(installed['provider_runtime_sources']) != expected:
                raise AssertionError('Installed provider runtime membership differs from its committed manifest')
            for name, digest in installed['provider_runtime_sources'].items():
                raw = subprocess.run(['git', '-C', str(self.repo), 'show',
                    record['labels']['org.opencontainers.image.revision'] + ':' + name],
                    check=True, capture_output=True, timeout=self.observation_seconds(30)).stdout
                if sha256(raw).hexdigest() != digest:
                    raise AssertionError('Installed provider source differs from its committed revision: ' + name)
            self.write(role + '-installed.json', installed)

    def probe(self, image, arguments):
        """Bind a bounded metadata probe to its container before starting it."""
        self.probe_number += 1
        service = 'probe-' + str(self.probe_number)
        name = self.owner + '-' + service
        self.write(service + '.json', {'name': name, 'owner': self.owner, 'image': image})
        # An uncertain create cannot start work. If it leaves a stopped object,
        # its exact name/labels remain available and later admission refuses it.
        created = self.run_command([*self.docker, 'create', '--name', name,
            '--label', OWNER_LABEL + '=' + self.owner,
            '--label', 'com.docker.compose.project=' + self.owner,
            '--label', 'com.docker.compose.service=' + service,
            '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--user', '65532:65532',
            '--pids-limit', '64', '--cpus', '1', '--memory', '256m', '--memory-swap', '256m',
            '--entrypoint', 'python', image, *arguments])
        identity = created.stdout.strip()
        if not re.fullmatch(r'[0-9a-f]{64}', identity):
            raise ValueError('Probe creation did not return an immutable container identity; retain its named object')
        failures, result = [], None
        try:
            result = self.run_command([*self.docker, 'start', '--attach', identity])
        except BaseException as cause:
            failures.append(cause)
        was_containing = self._containing
        self._containing = True
        try:
            record, = self.engine_json('container', 'inspect', identity)
            labels = record['Config']['Labels']
            if (record['Id'] != identity or labels.get(OWNER_LABEL) != self.owner
                    or labels.get('com.docker.compose.project') != self.owner
                    or labels.get('com.docker.compose.service') != service):
                raise ValueError('Cannot confirm original probe ownership; retain its resource')
            if record['State']['Running']:
                self.run_command([*self.docker, 'stop', '--timeout', '5', identity])
            self.run_command([*self.docker, 'rm', identity])
        except BaseException as cause:
            failures.append(cause)
        finally:
            self._containing = was_containing
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup('Original metadata probe and independent containment failures', failures)
        return result

    def observation_seconds(self, maximum):
        """Containment keeps its own allowance after campaign observation expires."""
        deadlines = [value for value in (getattr(self, '_campaign_not_after', None),
                                        getattr(self, '_observation_not_after', None)) if value is not None]
        if self._containing or not deadlines:
            return maximum
        remaining = min(deadlines) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Local service qualification exceeded its original campaign observation budget')
        return min(maximum, remaining)

    def run_command(self, command, *, check=True):
        if self._stop_requested and not self._containing:
            raise KeyboardInterrupt('Qualification stopping; retain and contain its original resources')
        try:
            result = subprocess.run(command, env=self.env, capture_output=True, text=True, check=False,
                                    timeout=self.observation_seconds(90))
        except subprocess.TimeoutExpired as cause:
            with (self.output / 'commands.jsonl').open('a') as stream:
                stream.write(json.dumps({'argv': command, 'exit_code': None, 'completion_unknown': True}) + '\n')
            raise
        with (self.output / 'commands.jsonl').open('a') as stream:
            stream.write(json.dumps({'argv': command, 'exit_code': result.returncode,
                                      'stdout': result.stdout, 'stderr': result.stderr}) + '\n')
        if check and result.returncode:
            raise RuntimeError(f'Qualification command failed ({result.returncode}): {command[:4]}: {result.stderr[-2000:]}')
        return result

    def engine_json(self, *arguments):
        # During initial admission env is not constructed yet; explicit --host
        # remains the sole engine selector and no Compose operation occurs.
        result = subprocess.run([*self.docker, *arguments], env=self.env, check=True, capture_output=True,
                                text=True, timeout=self.observation_seconds(30))
        return json.loads(result.stdout)

    def compose_run(self, *arguments, check=True):
        return self.run_command([*self.compose, *arguments], check=check)

    def write(self, name, value):
        (self.output / name).write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')

    def containers(self):
        ids = self.run_command([*self.docker, 'ps', '--all', '--quiet', '--no-trunc', '--filter',
                                'label=' + OWNER_LABEL + '=' + self.owner]).stdout.split()
        owned = {}
        for identity in ids:
            if not re.fullmatch(r'[0-9a-f]{64}', identity):
                raise ValueError('Compose returned a malformed container ID')
            record, = self.engine_json('container', 'inspect', identity)
            labels = record['Config']['Labels']
            if record['Id'] != identity:
                raise ValueError('Engine inspection changed the selected container identity')
            if labels.get(OWNER_LABEL) != self.owner or labels.get('com.docker.compose.project') != self.owner:
                raise ValueError('Refusing to operate on a container without this qualification ownership')
            owned[labels['com.docker.compose.service']] = record
        return owned

    def peer_file(self, peer, name):
        result = self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c',
            'import pathlib,sys; p=pathlib.Path(sys.argv[1]); print(p.read_text() if p.is_file() else "null")',
            '/fixture-state/' + name])
        return json.loads(result.stdout)

    def wait(self, predicate, seconds):
        deadline = time.monotonic() + seconds
        previous = getattr(self, '_observation_not_after', None)
        self._observation_not_after = min(deadline, previous) if previous is not None else deadline
        try:
            while True:
                self.observation_seconds(90)
                value = predicate()
                self.observation_seconds(90)
                if value:
                    return value
                time.sleep(max(0, min(0.2, deadline - time.monotonic())))
        finally:
            self._observation_not_after = previous

    def runtime_probe(self, container, *, scientific):
        program = r"""import json,pathlib,sys
root=pathlib.Path('/sys/fs/cgroup')
resources={name:(root/name).read_text().strip() for name in
           ('cpu.max','memory.max','memory.swap.max','pids.max','memory.current','memory.peak')}
workers=[]
for proc in pathlib.Path('/proc').glob('[0-9]*'):
    try:
        argv=proc.joinpath('cmdline').read_bytes().decode().split(chr(0))
        if argv[1:3] == ['-m','provider_core.process_worker']:
            workers.append({'pid':int(proc.name),'operation':argv[argv.index('--operation')+1],
                            'cgroup':proc.joinpath('cgroup').read_text(),
                            'start_time':proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]})
    except FileNotFoundError:
        continue
print(json.dumps({'resources':resources,'workers':workers,'interfaces':sorted(p.name for p in pathlib.Path('/sys/class/net').iterdir())}))
"""
        result = self.run_command([*self.docker, 'exec', container['Id'], 'python', '-P', '-B', '-c', program])
        observed = json.loads(result.stdout)
        resources = observed['resources']
        quota, period = (int(value) for value in resources['cpu.max'].split())
        expected_cpu, expected_memory, expected_pids = (4, 12 * 1024**3, 256) if scientific else (1, 256 * 1024**2, 64)
        if (quota / period != expected_cpu or int(resources['memory.max']) != expected_memory
                or int(resources['memory.swap.max']) != 0 or int(resources['pids.max']) != expected_pids):
            raise AssertionError('Actual cgroup ceilings differ from the selected qualification budget')
        if scientific and (len(observed['workers']) != 1 or observed['interfaces'] != ['lo']):
            raise AssertionError('Scientific runner requires one installed child and networkless scope')
        return observed

    def execute(self):
        campaign_not_after = time.monotonic() + 600
        self._campaign_not_after = campaign_not_after
        self.refuse_existing_qualification()
        self.verify_installations(self.installation_records, self.pinned_wheel)
        memory = self.probe(self.env['PROVIDER_IMAGE_REF'], ['-I', '-B', '-c',
            "from pathlib import Path; print(next(int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemAvailable:')))"])
        available = int(memory.stdout)
        self.write('engine-memory.json', {'available_bytes': available, 'minimum_bytes': 35165044736})
        if available < 35165044736:
            raise RuntimeError('Insufficient current engine memory for the selected test budget plus headroom')
        rendered = json.loads(self.compose_run('config', '--format', 'json').stdout)
        self.write('compose.json', rendered)
        failures = []
        try:
            self.compose_run('run', '--rm', '--no-deps', '--no-TTY', 'initializer')
            self.compose_run('up', '-d', '--pull', 'never', 'fixture')
            peer = self.containers()['fixture']
            self.wait(lambda: self.peer_file(peer, 'ready.json'), min(30, max(0, campaign_not_after - time.monotonic())))
            self.compose_run('up', '-d', '--pull', 'never', 'hf-runner', 'chf-runner', 'provider')
            started = self.containers()
            self.write('started.json', started)
            def ready():
                state, = self.engine_json('container', 'inspect', started['provider']['Id'])
                if not state['State']['Running']:
                    raise RuntimeError('Actual provider exited before readiness; inspect retained provider.log')
                return self.run_command([*self.docker, 'exec', started['provider']['Id'], 'python', '-I', '-B', '-c',
                    "from pathlib import Path; print(int(Path('/run/nmrpeak-provider/ready').is_file()))"]).stdout.strip() == '1'

            self.wait(ready, min(240, max(0, campaign_not_after - time.monotonic())))
            before = {role: self.runtime_probe(started[role], scientific=role != 'provider')
                      for role in ('provider', 'hf-runner', 'chf-runner')}
            self.write('ready-runtime.json', before)
            self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c',
                "from pathlib import Path; Path('/fixture-state/release-jobs').touch()"])

            def completed():
                failed = self.peer_file(peer, 'failed.json')
                if failed:
                    raise RuntimeError('Fixture rejected the actual service output: ' + str(failed))
                state, = self.engine_json('container', 'inspect', started['provider']['Id'])
                if not state['State']['Running']:
                    raise RuntimeError('Actual provider exited before the selected calculations completed')
                return self.peer_file(peer, 'passed.json')

            self.write('result.json', self.wait(completed, max(0, campaign_not_after - time.monotonic())))
            after = {role: self.runtime_probe(started[role], scientific=role != 'provider')
                     for role in ('provider', 'hf-runner', 'chf-runner')}
            self.write('completed-runtime.json', after)
            for role in ('hf-runner', 'chf-runner'):
                if before[role]['workers'] != after[role]['workers']:
                    raise AssertionError('Sampled scientific worker process changed across the request history')
            self.observation_seconds(90)
        except BaseException as cause:
            failures.append(cause)
        try:
            self.stop_and_remove()
        except BaseException as cause:
            failures.append(cause)
        print('Qualification artifacts: ' + str(self.output), flush=True)
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise BaseExceptionGroup('Qualification and independent fixture containment failures', failures)

    def stop_and_remove(self):
        self._containing = True
        owned = self.containers()
        self.write('before-stop.json', owned)
        failures, timings = [], {}
        for service in ('provider', 'hf-runner', 'chf-runner', 'fixture', 'initializer'):
            if service not in owned:
                continue
            identity = owned[service]['Id']
            try:
                stop_started = time.monotonic()
                self.run_command([*self.docker, 'stop', '--timeout', '60', identity])
                timings[service] = time.monotonic() - stop_started
                if service == 'provider':
                    result, = self.engine_json('container', 'inspect', identity)
                    if result['State']['ExitCode'] != 0:
                        failures.append(RuntimeError('Actual provider did not confirm normal scientific shutdown'))
                    observations = {}
                    for role in ('hf-runner', 'chf-runner'):
                        if role not in owned:
                            continue
                        command = [*self.docker, 'exec', owned[role]['Id'], 'python', '-P', '-B', '-c',
                            "import json,pathlib; print(json.dumps({'scratch': [p.name for p in pathlib.Path('/tmp/nmrpeak-native-scratch').iterdir()], 'workers': [p.parent.name for p in pathlib.Path('/proc').glob('[0-9]*/cmdline') if p.read_bytes().split(bytes([0]))[1:3] == [b'-m',b'provider_core.process_worker']]}))"]
                        observation = json.loads(self.run_command(command).stdout)
                        observations[role] = observation
                        if observation['workers'] or observation['scratch']:
                            failures.append(RuntimeError('Scientific child or native scratch remained after provider shutdown: ' + role))
                    self.write('scientific-stop.json', observations)
                logs = self.run_command([*self.docker, 'logs', identity], check=False)
                (self.output / (service + '.log')).write_text(logs.stdout + logs.stderr)
            except BaseException as cause:
                failures.append(cause)
        try:
            stopped = self.containers()
            self.write('stopped.json', stopped)
            self.write('stop-timings.json', timings)
        except BaseException as cause:
            raise BaseExceptionGroup('Stop and subsequent inventory failures; retain resources', [*failures, cause])
        for service, record in stopped.items():
            if record['State']['Running']:
                failures.append(RuntimeError('Fixture containment remains unconfirmed: ' + service))
        if failures:
            raise BaseExceptionGroup('Original fixture stop failures; retain resources', failures)
        if 'fixture' in stopped:
            self.run_command([*self.docker, 'cp', stopped['fixture']['Id'] + ':/fixture-state/.',
                              str(self.output / 'fixture-artifacts')])
        for record in stopped.values():
            self.run_command([*self.docker, 'rm', record['Id']])
        volumes = self.run_command([*self.docker, 'volume', 'ls', '--quiet', '--filter',
                                    'label=' + OWNER_LABEL + '=' + self.owner]).stdout.split()
        for name in volumes:
            record, = self.engine_json('volume', 'inspect', name)
            if (record['Labels'].get(OWNER_LABEL) != self.owner
                    or record['Labels'].get('com.docker.compose.project') != self.owner):
                raise ValueError('Refusing removal of an unowned qualification volume')
            attached = self.run_command([*self.docker, 'ps', '--all', '--quiet', '--filter', 'volume=' + name])
            if attached.stdout.strip():
                raise RuntimeError('Qualification volume still has a container owner; preserve it')
            self.run_command([*self.docker, 'volume', 'rm', name])
        self.write('fixture-containment.json', {'containers_stopped_and_removed': list(stopped),
            'owned_volumes_removed': volumes, 'scientific_cleanup_claimed': False})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--images', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--fixture-image', required=True)
    args = parser.parse_args()
    owner = LocalServiceQualification(args)
    def stop(_number, _frame):
        owner._stop_requested = True
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, stop)
    owner.execute()


if __name__ == '__main__':
    main()
