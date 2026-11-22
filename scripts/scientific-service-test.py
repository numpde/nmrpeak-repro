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
        self.startup_fault = None
        self.handoff_family = None if args.handoff_kill == 'none' else args.handoff_kill
        self.delivery_family = None if args.delivery_loss == 'none' else args.delivery_loss
        self.active_fault = None
        self.idle_fault = None if args.idle_kill == 'none' else {'family': args.idle_kill, 'action': 'kill'}
        if args.active_fault != 'none':
            family, action = args.active_fault.split('-')
            self.active_fault = {'family': family, 'action': action}
        if self.handoff_family is not None and args.startup_fault != 'none':
            raise ValueError('Select one startup or handoff fault per qualification campaign')
        if self.delivery_family is not None and (self.handoff_family is not None or args.startup_fault != 'none'):
            raise ValueError('Select one delivery, startup or child-death fault per qualification campaign')
        if self.active_fault is not None and (self.delivery_family is not None or self.handoff_family is not None
                                              or args.startup_fault != 'none'):
            raise ValueError('Select one active, delivery, startup or handoff fault per qualification campaign')
        self._handoff_death = None
        self._idle_death = None
        if self.idle_fault is not None and (self.active_fault is not None or self.delivery_family is not None
                                            or self.handoff_family is not None or args.startup_fault != 'none'):
            raise ValueError('Select idle worker death separately from other qualification faults')
        self._active_event = None
        if args.startup_fault != 'none':
            family, action = args.startup_fault.split('-')
            self.startup_fault = {'family': family, 'action': action}
        self.owner = 'nmrpeak-sdk-service-' + secrets.token_hex(6)
        self.fault_root = '/tmp/' + self.owner + '-startup-fault'
        self.handoff_root = '/tmp/' + self.owner + '-handoff'
        if self.idle_fault is not None:
            self.handoff_root = '/run/nmrpeak-provider/' + self.idle_fault['family'] + '/qualification-idle'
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
        fault = self.startup_fault or self.active_fault or self.idle_fault
        if fault is not None:
            if not args.baseline:
                raise ValueError('Sibling fault qualification requires an explicit prior normal-run result')
            baseline_path = Path(args.baseline).resolve(strict=True)
            baseline = json.loads(baseline_path.read_text())
            stopped = json.loads(baseline_path.with_name('stopped.json').read_text())
            for service, field in (('provider', 'PROVIDER_IMAGE_REF'), ('hf-runner', 'HF_RUNNER_IMAGE_REF'),
                                   ('chf-runner', 'CHF_RUNNER_IMAGE_REF')):
                if stopped[service]['Image'] != self.env[field]:
                    raise ValueError('Startup fault baseline must use these exact installed runtime images')
            if len(baseline['reports']) != 6 or baseline['model_requests'] != 2:
                raise ValueError('Startup fault baseline must contain all six normal reference reports')
            fault['baseline_route_seconds'] = {
                job: report['start_to_local_acceptance_seconds'] for job, report in baseline['reports'].items()}
            fault['baseline_sha256'] = sha256(baseline_path.read_bytes()).hexdigest()
            fault['baseline_path'] = str(baseline_path)
            self.baseline_directory = baseline_path.parent
            if not (self.baseline_directory / 'fixture-artifacts/scientific-profile.json').is_file():
                raise ValueError('Startup fault baseline must record its actual scientific/observation profile')
            selection['startup_fault' if self.startup_fault is not None else
                      'idle_fault' if self.idle_fault is not None else 'active_fault'] = fault
        if self.delivery_family is not None:
            selection['delivery_loss_family'] = self.delivery_family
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
        if (self.handoff_family is not None or self.delivery_family is not None
                or self.active_fault is not None or self.idle_fault is not None):
            helper = snapshot / 'tests/installed/handoff_fault.py'
            family = self.handoff_family or self.delivery_family or (self.active_fault or self.idle_fault)['family']
            mode = ('capture-kill' if self.handoff_family is not None else
                    'ack-loss' if self.delivery_family is not None else
                    'idle' if self.idle_fault is not None else
                    'cleanup' if self.active_fault['action'] == 'cleanup' else 'active')
            suffix = {'capture-kill': '-2-small-prose', 'ack-loss': '-0-small-structured',
                      'active': '-1-medium-structured', 'cleanup': '-1-medium-structured', 'idle': ''}[mode]
            self.handoff_job = None if mode == 'idle' else 'job:' + family + suffix
            target_arguments = ['--family', family] if mode == 'idle' else ['--job', self.handoff_job]
            overlay = self.output / 'handoff-compose.json'
            services = {'provider': {
                'entrypoint': ['python', '-P', '-B', '/run/qualification/handoff_fault.py',
                               '--root', self.handoff_root, *target_arguments, '--mode', mode],
                'volumes': [{'type': 'bind', 'source': str(helper),
                             'target': '/run/qualification/handoff_fault.py', 'read_only': True,
                             'bind': {'create_host_path': False}}]}}
            if self.active_fault is not None:
                services[family + '-runner'] = {'volumes': [{'type': 'bind',
                    'source': str(snapshot / 'tests/installed' / (
                        'pending_cleanup_fault.py' if mode == 'cleanup' else 'active_science_fault.py')),
                    'target': '/opt/nmrpeak/nmrpeak_provider/qualification_fault.py', 'read_only': True,
                    'bind': {'create_host_path': False}}]}
            overlay.write_text(json.dumps({'services': services}) + '\n')
            self.compose.extend(('-f', str(overlay)))
            parameters = ({'withdrawal_seconds': 10, 'stage': 'captured_success_before_retirement_and_delivery'}
                          if mode == 'capture-kill' else
                          {'hold_seconds': 2, 'observation_seconds': 4, 'retry_seconds': 5,
                           'stage': 'lost_ack_after_durable_enqueue'} if mode == 'ack-loss' else
                          {'control_gap_seconds': 4, 'route_overhead_seconds': 10, 'withdrawal_seconds': 10,
                           'retirement_seconds': 31, 'observer_seconds': 120,
                           'stage': 'scientific_generate_entered_before_neural_calculation'})
            if mode == 'cleanup':
                parameters['stage'] = 'scientific_close_pending_until_first_healthy_reference_report'
            if mode == 'idle':
                parameters['stage'] = 'both_offerings_acknowledged_before_any_attempt'
            self.write('handoff-selection.json', {'family': family, 'job_ref': self.handoff_job, 'mode': mode,
                'helper_sha256': sha256(helper.read_bytes()).hexdigest(),
                **({'gate_seconds': 30} if mode in ('capture-kill', 'ack-loss') else {}), **parameters})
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
        filenames = re.findall(r'provider-core\s+@\s+\S*/([A-Za-z0-9_.-]+\.whl)(?=\s|$)', declaration)
        if len(filenames) != 1:
            raise ValueError('SDK source declaration must identify one wheel filename for installed verification')
        wheel = Path(os.environ['NMRPEAK_WHEELHOUSE_INPUT']) / filenames[0]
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
        deadlines = [getattr(self, '_observation_not_after', None)]
        if not self._containing:
            deadlines.append(getattr(self, '_campaign_not_after', None))
        deadlines = [value for value in deadlines if value is not None]
        if not deadlines:
            return maximum
        remaining = min(deadlines) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Local service qualification exceeded its original observation allowance')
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

    def runtime_probe(self, container, *, scientific, expected_workers=1):
        program = r"""import errno,json,os,pathlib,socket,sys
import nmrpeak_provider
root=pathlib.Path('/sys/fs/cgroup')
resources={name:(root/name).read_text().strip() for name in
           ('cpu.max','memory.max','memory.swap.max','pids.max','memory.current','memory.peak')}
workers=[]
grants=[]
def credentials(proc):
    fields=dict(line.split(':',1) for line in proc.joinpath('status').read_text().splitlines())
    return {name:fields[name].split() for name in ('Uid','Gid','Groups','CapEff','NoNewPrivs')}
def namespaces(proc):
    return {name:os.readlink(proc/'ns'/name) for name in ('user','mnt','net')}
for proc in pathlib.Path('/proc').glob('[0-9]*'):
    try:
        argv=proc.joinpath('cmdline').read_bytes().decode().split(chr(0))
        if argv[1:3] == ['-m','provider_core.process_worker']:
            workers.append({'pid':int(proc.name),'operation':argv[argv.index('--operation')+1],
                            'cgroup':proc.joinpath('cgroup').read_text(),
                            'start_time':proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19]})
    except FileNotFoundError:
        continue
for worker in workers:
    proc=pathlib.Path('/proc')/str(worker['pid'])
    identity=credentials(proc)
    spaces=namespaces(proc)
    if identity != credentials(pathlib.Path('/proc/self')) or spaces != namespaces(pathlib.Path('/proc/self')):
        raise AssertionError('Access observer does not share scientific worker credentials and namespaces')
    if identity['Uid'] != ['65532']*4 or identity['Gid'] != ['65532']*4 or identity['NoNewPrivs'] != ['1'] or int(identity['CapEff'][0],16):
        raise AssertionError('Scientific worker has unexpected effective privileges')
    environment=sorted(item.split(b'=',1)[0].decode() for item in proc.joinpath('environ').read_bytes().split(b'\0') if item)
    descriptors={entry.name:os.readlink(entry) for entry in proc.joinpath('fd').iterdir()}
    storage={}
    for path,limit in (('/tmp',2*1024**3),('/dev/shm',1024**3),('/run/nmrpeak',1024**2)):
        filesystem=os.statvfs(path)
        storage[path]=filesystem.f_frsize*filesystem.f_blocks
        if storage[path] != limit:
            raise AssertionError('Scientific writable filesystem differs from its selected size ceiling')
    session_fd=proc.joinpath('cmdline').read_bytes().decode().split(chr(0))
    session_fd=session_fd[session_fd.index('--session-fd')+1]
    # The worker also creates asyncio's local wakeup socketpair. Check actual
    # socket types rather than pretending every held socket was inherited.
    sockets=[fd for fd,target in descriptors.items() if target.startswith('socket:[')]
    unix_inodes={line.split()[6] for line in proc.joinpath('net/unix').read_text().splitlines()[1:]}
    if session_fd not in sockets or any(descriptors[fd][8:-1] not in unix_inodes for fd in sockets):
        raise AssertionError('Scientific session socket is missing or the worker holds a non-Unix socket')
    denied={}
    source=pathlib.Path(nmrpeak_provider.__file__).with_name('nmrpeak_science.py')
    for name,path in (('checkpoint','/checkpoint/checkpoint.pt'),('source',source)):
        try:
            descriptor=os.open(path,os.O_WRONLY|os.O_CLOEXEC)
        except OSError as error:
            if error.errno not in (errno.EROFS,errno.EACCES):
                raise
            denied[name]=error.errno
        else:
            os.close(descriptor)
            raise AssertionError('Matched access observer can open read-only scientific material for writing')
    with socket.socket() as connection:
        connection.settimeout(0.25)
        try:
            connection.connect(('192.0.2.1',9))
        except OSError as error:
            if error.errno != errno.ENETUNREACH:
                raise
            denied['external_network']=error.errno
        else:
            raise AssertionError('Scientific namespace allowed an external connection')
    if proc.joinpath('stat').read_text().rsplit(')',1)[1].split()[19] != worker['start_time']:
        raise AssertionError('Scientific worker changed during grant inspection')
    grants.append({'worker':worker,'credentials':identity,'namespaces':spaces,'environment_keys':environment,
                   'descriptors':descriptors,'storage_bytes':storage,'denied_accesses':denied,'observer_matches_worker':True})
print(json.dumps({'resources':resources,'workers':workers,'grants':grants,'interfaces':sorted(p.name for p in pathlib.Path('/sys/class/net').iterdir())}))
"""
        result = self.run_command([*self.docker, 'exec', container['Id'], 'python', '-P', '-B', '-c', program])
        observed = json.loads(result.stdout)
        resources = observed['resources']
        quota, period = (int(value) for value in resources['cpu.max'].split())
        expected_cpu, expected_memory, expected_pids = (4, 12 * 1024**3, 256) if scientific else (1, 256 * 1024**2, 64)
        if (quota / period != expected_cpu or int(resources['memory.max']) != expected_memory
                or int(resources['memory.swap.max']) != 0 or int(resources['pids.max']) != expected_pids):
            raise AssertionError('Actual cgroup ceilings differ from the selected qualification budget')
        if scientific and (len(observed['workers']) != expected_workers or observed['interfaces'] != ['lo']):
            raise AssertionError('Scientific runner differs from its selected original-child and network scope')
        if scientific:
            role = container['Config']['Labels']['com.docker.compose.service'].removesuffix('-runner')
            mounts = {mount['Destination']: mount for mount in container['Mounts']}
            expected_mounts = {'/checkpoint', '/run/nmrpeak'}
            if self.active_fault is not None and role == self.active_fault['family']:
                target = '/opt/nmrpeak/nmrpeak_provider/qualification_fault.py'
                expected_mounts.add(target)
                if (target not in mounts or mounts[target]['RW'] or mounts[target]['Type'] != 'bind'
                        or mounts[target]['Source'] != str(self.output / 'source/tests/installed' / (
                            'pending_cleanup_fault.py' if self.active_fault['action'] == 'cleanup' else 'active_science_fault.py'))):
                    raise AssertionError('Active-science fault must grant only the exact read-only test constructor')
            if (set(mounts) != expected_mounts
                    or mounts['/checkpoint']['RW'] or not mounts['/run/nmrpeak']['RW']
                    or mounts['/checkpoint']['Name'] != self.env[role.upper() + '_CHECKPOINT_VOLUME']
                    or mounts['/run/nmrpeak']['Name'] != self.owner + '_' + role + '-session'
                    or not container['HostConfig']['ReadonlyRootfs']):
                raise AssertionError('Scientific mounts grant more than the own checkpoint and session')
            expected_keys = {entry.split('=', 1)[0] for entry in container['Config']['Env']} | {'HOSTNAME', 'TMPDIR'}
            for grant in observed['grants']:
                if set(grant['environment_keys']) != expected_keys:
                    raise AssertionError('Scientific worker environment keys differ from its explicit supervisor grants')
        return observed

    def fault_status(self, container, *, check=True):
        program = ('import json,pathlib,sys; root=pathlib.Path(sys.argv[1]); '
                   'value={p.name:json.loads(p.read_text()) for p in root.glob("*.json")}; '
                   'log=root/"observer.log"; '
                   'value["observer_log"]=log.read_text() if log.is_file() else None; print(json.dumps(value))')
        result = self.run_command([*self.docker, 'exec', container['Id'], 'python', '-P', '-B', '-c',
                                   program, self.fault_root])
        status = json.loads(result.stdout)
        self.write('startup-fault.json', status)
        if check and 'failed.json' in status:
            raise RuntimeError('Original startup fault observer failed: ' + str(status['failed.json']))
        return status

    def handoff_status(self, provider, *, root=None):
        program = '''import json,pathlib,sys
root=pathlib.Path(sys.argv[1])
value={p.name:json.loads(p.read_text()) for p in root.glob('*.json')}
for key,name in (('generation_submissions','submissions.jsonl'),('delivery_events','delivery-events.jsonl'),
                 ('idle_events','idle-events.jsonl')):
    path=root/name
    value[key]=[json.loads(line) for line in path.read_text().splitlines()] if path.is_file() else []
print(json.dumps(value))
'''
        result = self.run_command([*self.docker, 'exec', provider['Id'], 'python', '-I', '-B', '-c',
                                   program, self.handoff_root if root is None else root])
        return json.loads(result.stdout)

    def accepted_handoffs(self, peer):
        program = ('import json,pathlib; p=pathlib.Path("/fixture-state/handoffs.jsonl"); '
                   'print(json.dumps([json.loads(line) for line in p.read_text().splitlines()] if p.is_file() else []))')
        result = self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c', program])
        return json.loads(result.stdout)

    def release_lost_ack(self, started, peer):
        def retry_held():
            failed = self.peer_file(peer, 'failed.json')
            if failed:
                raise RuntimeError('Delivery-loss fixture failed: ' + str(failed))
            return self.peer_file(peer, 'ack-retry-held.json')
        retry = self.wait(retry_held, 120)
        dropped = self.peer_file(peer, 'ack-dropped.json')
        receipt, row = dropped['receipt'], dropped['queue_row']
        if (retry['receipt'] != receipt or not 0 <= retry['since_drop_seconds'] <= 5 or row['state'] != 'pending'
                or row['body_sha256'] != receipt['body_sha256'] or not dropped['next_job_offered']):
            raise AssertionError('Lost acknowledgement does not name the original durable pending item')
        next_job = 'job:' + self.delivery_family + '-1-medium-structured'
        hold_started = time.monotonic()
        latest = {}
        def unconfirmed():
            state = self.handoff_status(started['provider'])
            events = state['delivery_events']
            identity = {'job_ref': self.handoff_job, 'attempt_ref': receipt['execution_attempt_ref']}
            starts = self.peer_file(peer, 'started-attempts.json') or {}
            if (state['generation_submissions'] != [identity] or next_job in starts
                    or any(event['event'] == 'accepted' for event in events)
                    or not any(event['event'] == 'failed' and event['exception_type'] == 'DeliveryUnavailable'
                               for event in events)
                    or len([event for event in events if event['event'] == 'submit']) != 2
                    or any(event['attempt_ref'] != receipt['execution_attempt_ref']
                           or event['body_sha256'] != receipt['body_sha256'] for event in events)):
                raise AssertionError('Unconfirmed delivery advanced the Attempt, science or receipt')
            latest.update({'client': state, 'started_attempts': starts, 'at': time.monotonic()})
            return time.monotonic() - hold_started >= 2
        self.wait(unconfirmed, 4)
        self.write('delivery-held.json', {'dropped': dropped, 'retry': retry,
            'hold_started_at': hold_started, 'hold_finished_at': time.monotonic(), 'last_observation': latest})
        self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c',
                          "from pathlib import Path; Path('/fixture-state/release-ack').touch()"])

    def verify_lost_ack(self, provider, peer):
        client = self.handoff_status(provider)
        events = client['delivery_events']
        accepted = [event for event in events if event['event'] == 'accepted']
        receipt = self.peer_file(peer, 'ack-dropped.json')['receipt']
        rows = self.accepted_handoffs(peer)
        target_rows = [row for row in rows if row['job_ref'] == self.handoff_job]
        result = self.peer_file(peer, 'passed.json')
        if (len(accepted) != 1 or accepted[0]['receipt'] != receipt
                or len([event for event in events if event['event'] == 'submit']) != 2
                or any(event['attempt_ref'] != receipt['execution_attempt_ref']
                       or event['body_sha256'] != receipt['body_sha256'] for event in events)
                or client['generation_submissions'] != [{'job_ref': self.handoff_job,
                                                         'attempt_ref': receipt['execution_attempt_ref']}]
                or len(target_rows) != 2 or len({row['exact_body_base64'] for row in target_rows}) != 1
                or len(result['queue_rows']) != 6
                or {row['job_ref'] for row in result['queue_rows']} != set(result['reports'])):
            raise AssertionError('Lost-ACK recovery changed science, report bytes or durable queue identity')
        self.write('delivery-finished.json', {'client': client, 'receipt': receipt,
            'target_handoffs': target_rows, 'queue_rows': result['queue_rows']})

    def kill_after_capture(self, started, before, peer):
        provider = started['provider']
        held = self.wait(lambda: self.handoff_status(provider).get('held.json'), 120)
        self.write('handoff-held.json', held)
        received = self.accepted_handoffs(peer)
        self.write('handoff-before-kill.json', received)
        if any(row['job_ref'] == self.handoff_job for row in received):
            raise AssertionError('Target report was already delivered before the held handoff fault')
        original, = before[self.handoff_family + '-runner']['workers']
        self._handoff_withdrawal_not_after = time.monotonic() + 10
        self._handoff_death = self.kill_original_worker(started[self.handoff_family + '-runner'], original)
        self.write('handoff-killed.json', self._handoff_death)
        self.run_command([*self.docker, 'exec', provider['Id'], 'python', '-I', '-B', '-c',
                          'import pathlib,sys; (pathlib.Path(sys.argv[1])/"release").touch()', self.handoff_root])

    def kill_original_worker(self, container, original):
        self.arm_worker_fault(container, worker=original, action='kill')
        return self.wait(lambda: self.fault_status(container).get('injected.json'), 10)

    def fault_idle_worker(self, started, before, peer, peer_ready):
        family = self.idle_fault['family']
        healthy = 'chf' if family == 'hf' else 'hf'
        kinds = set(peer_ready['analysis_kinds'].values())

        def initialized():
            status = self.handoff_status(started['provider'])
            acknowledged = [row for row in status['idle_events']
                            if row['event'] == 'hello_ack' and set(row['kinds']) == kinds]
            return acknowledged[-1] if acknowledged else None

        self._idle_initial = self.wait(initialized, 240)
        if set(self._idle_initial['allocations']) != {'nmrpeak_hf_v1', 'nmrpeak_chf_v1'}:
            raise AssertionError('Initial acknowledged offerings do not name both loaded original allocations')
        status = self.handoff_status(started['provider'])
        if (self.peer_file(peer, 'started-attempts.json') or self.accepted_handoffs(peer)
                or any(row['event'] == 'submission' for row in status['idle_events'])):
            raise AssertionError('Idle-death injection requires no prior Attempt or scientific submission')
        original, = before[family + '-runner']['workers']
        allocation = self._idle_initial['allocations']['nmrpeak_' + family + '_v1']
        if (allocation['operation'] != original['operation'] or allocation['analysis_open']
                or allocation['retirement_deadline'] is not None):
            raise AssertionError('Selected initialized allocation was active or already retiring before idle death')
        driver_clock = {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                        'offsets': Path('/proc/self/timens_offsets').read_text()}
        self.require_comparable_clocks(driver_clock, self._idle_initial['clock_basis'])
        self.require_comparable_clocks(peer_ready['clock_basis'], self._idle_initial['clock_basis'])
        self._idle_death = self.kill_original_worker(started[family + '-runner'], original)
        self.require_comparable_clocks(driver_clock, self._idle_death['clock_basis'])
        signal_at = self._idle_death['signal_at']
        if not self._idle_death['original_death_observed'] or signal_at > self._idle_death['at']:
            raise AssertionError('Idle worker death lacks its original pidfd-confirmed exit interval')

        def withdrawn():
            status = self.handoff_status(started['provider'])
            events = status['idle_events']
            facts = [row for row in events if row['event'] == 'withdrawn']
            acknowledgements = [row for row in events if row['event'] == 'hello_ack'
                                and row['at'] >= signal_at
                                and row['kinds'] == [peer_ready['analysis_kinds'][healthy]]]
            if not facts or not acknowledgements:
                return None
            fact, = facts
            acknowledged = acknowledgements[0]
            requests = self.peer_file(peer, 'announcements.json') or []
            matching_request = any(row['kinds'] == acknowledged['kinds']
                                   and signal_at <= row['at'] <= acknowledged['at'] for row in requests)
            expected = {'role': 'nmrpeak_' + family + '_v1', 'generation': allocation['generation'],
                        'operation': original['operation'], 'returncode': -signal.SIGKILL}
            if (fact['original_exit'] != expected or not fact['same_cause']
                    or fact['operation'] != original['operation'] or fact['analysis_open']
                    or fact['retirement_requested'] or fact['retirement_deadline'] is not None
                    or not matching_request
                    or not signal_at <= fact['at'] <= acknowledged['at'] <= signal_at + 10):
                raise AssertionError('Idle withdrawal lost exit identity, spent cleanup allowance or missed Hello budget')
            self._idle_ack = acknowledged
            return status

        status = self.wait(withdrawn, max(0, signal_at + 10 - time.monotonic()))
        self.write('idle-withdrawal.json', {'initial': self._idle_initial, 'death': self._idle_death,
            'acknowledged': self._idle_ack, 'events': status['idle_events'],
            'exit_to_ack_upper_bound_seconds': self._idle_ack['at'] - signal_at})
        self.require_idle_readiness(status, self._idle_ack['at'])

    def require_idle_readiness(self, status, until):
        events = [row for row in status['idle_events'] if row['event'] == 'readiness']
        signal_at = self._idle_death['signal_at']
        if (not any(row['ready'] and row['at'] <= signal_at for row in events)
                or any(not row['ready'] and signal_at <= row['at'] <= until for row in events)):
            raise AssertionError('Provider readiness did not survive the original idle worker loss')

    def verify_idle_history(self, started, peer, healthy):
        family = self.idle_fault['family']
        sibling = 'chf' if family == 'hf' else 'hf'
        status = self.handoff_status(started['provider'])
        expected = {'job:' + sibling + '-' + suffix for suffix in
                    ('0-small-structured', '1-medium-structured', '2-small-prose')}
        calls = [row for row in status['idle_events'] if row['event'] == 'submission']
        generations = [row['job_ref'] for row in calls if row['generation']]
        handoffs = self.accepted_handoffs(peer)
        if (set(healthy['started']) != expected
                or len(generations) != 3 or set(generations) != expected
                or any(row['runner_ref'] != 'nmrpeak_' + sibling + '_v1' for row in calls)
                or any(row['started_at'] < self._idle_ack['at'] for row in healthy['reports'].values())
                or len(handoffs) != 3 or {row['job_ref'] for row in handoffs} != expected):
            raise AssertionError('Idle exit created a target Attempt, replay or handoff, or preceded corrected Hello')
        self.require_idle_readiness(status, time.monotonic())
        self.write('idle-history.json', {'events': status['idle_events'], 'healthy': healthy})

    def verify_idle_retirement(self, runner):
        status = self.handoff_status(runner, root='/run/nmrpeak/qualification-idle')
        self.require_idle_readiness(status, self._idle_stop_at)
        stopped_readiness = [row for row in status['idle_events']
                             if row['event'] == 'readiness' and not row['ready']]
        if len(stopped_readiness) != 1 or stopped_readiness[0]['at'] < self._idle_stop_at:
            raise AssertionError('Readiness removal did not belong to deliberate provider shutdown')
        retired, = [row for row in status['idle_events'] if row['event'] == 'retired']
        allocation = self._idle_initial['allocations']['nmrpeak_' + self.idle_fault['family'] + '_v1']
        expected = {'role': 'nmrpeak_' + self.idle_fault['family'] + '_v1',
                    'generation': allocation['generation'], 'operation': allocation['operation'],
                    'returncode': -signal.SIGKILL}
        if (retired['operation'] != self._idle_death['worker']['operation']
                or retired['original_exit'] != expected
                or retired['returncode'] != -signal.SIGKILL
                or not retired['settled'] or not retired['scratch_released']
                or retired['at'] - retired['requested_at'] > 31):
            raise AssertionError('Idle worker native retirement lost original evidence or exceeded cleanup allowance')
        self.write('idle-retirement.json', {'stop_intent_at': self._idle_stop_at, **status})

    def fault_active_science(self, started, before, peer):
        family = self.active_fault['family']
        target = started[family + '-runner']
        program = '''import json,pathlib
root=pathlib.Path('/tmp/nmrpeak-active-science')
path=root/'held.json'
held=json.loads(path.read_text()) if path.exists() else None
if held is not None:
    held['process_state']=(pathlib.Path('/proc')/str(held['pid'])/'stat').read_text().rsplit(')',1)[1].split()[0]
print(json.dumps(held))
'''
        def stopped():
            failed = self.peer_file(peer, 'failed.json')
            if failed:
                raise RuntimeError('Active-science fixture failed before injection: ' + str(failed))
            state, = self.engine_json('container', 'inspect', started['provider']['Id'])
            if not state['State']['Running']:
                raise RuntimeError('Provider exited before the active scientific gate')
            sampled = self.run_command([*self.docker, 'exec', target['Id'], 'python', '-I', '-B', '-c', program])
            held = json.loads(sampled.stdout)
            return held if held is not None and held['process_state'] == 'T' else None
        held = self.wait(stopped, 120)
        original, = before[family + '-runner']['workers']
        client = self.handoff_status(started['provider'])
        starts = self.peer_file(peer, 'started-attempts.json')
        if (held['pid'] != original['pid'] or held['generation'] != 2
                or client['generation_submissions'] != [{'job_ref': self.handoff_job,
                                                          'attempt_ref': starts[self.handoff_job]}]
                or any(not job.startswith('job:' + family + '-') for job in starts)):
            raise AssertionError('Active gate does not own the original target generation before healthy admission')
        self._active_withdrawal_not_after = time.monotonic() + 10
        self._active_retirement_not_after = time.monotonic() + 31
        if self.active_fault['action'] == 'kill':
            self._active_event = self.kill_original_worker(target, original)
            self.write('active-killed.json', {'held': held, 'client': client, **self._active_event})
        else:
            self.arm_worker_fault(target, worker=original)
            self._active_event = self.wait(lambda: self.fault_status(target).get('injected.json'), 10)
            self.write('active-held.json', {'held': held, 'client': client, **self._active_event})
        self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c',
                          "from pathlib import Path; Path('/fixture-state/release-healthy').touch()"])
        healthy = 'chf' if family == 'hf' else 'hf'
        ready = self.peer_file(peer, 'ready.json')
        def withdrawn():
            announcements = self.peer_file(peer, 'announcements.json') or []
            return announcements and announcements[-1]['kinds'] == [ready['analysis_kinds'][healthy]]
        self.wait(withdrawn, max(0, self._active_withdrawal_not_after - time.monotonic()))
        self.write('active-withdrawal.json', {'observed_at': time.monotonic(),
            'not_after': self._active_withdrawal_not_after,
            'announcements': self.peer_file(peer, 'announcements.json')})

    def arm_worker_fault(self, container, *, worker=None, action=None):
        program = (self.repo / 'tests/installed/startup_fault.py').read_text()
        if action is None:
            action = (self.startup_fault or self.active_fault)['action']
        self.write('startup-fault-intent.json', {'container_id': container['Id'], 'root': self.fault_root,
            'action': action, 'worker': worker, 'helper_sha256': sha256(program.encode()).hexdigest()})
        setup = ('import pathlib,sys; root=pathlib.Path(sys.argv[1]); root.mkdir(mode=0o700); '
                 '(root/"startup_fault.py").write_text(sys.argv[2]); (root/"observer.log").touch(mode=0o600)')
        self.run_command([*self.docker, 'exec', container['Id'], 'python', '-P', '-B', '-c',
                          setup, self.fault_root, program])
        bootstrap = ('import os,pathlib,sys; root=pathlib.Path(sys.argv[1]); '
                     'fd=os.open(root/"observer.log",os.O_WRONLY|os.O_APPEND); '
                     'os.dup2(fd,1); os.dup2(fd,2); os.close(fd); '
                     'os.execv(sys.executable,[sys.executable,"-P","-B",str(root/"startup_fault.py"),'
                     '"--root",str(root),"--action",sys.argv[2],"--worker-json",sys.argv[3]])')
        self.run_command([*self.docker, 'exec', '--detach', container['Id'], 'python', '-P', '-B', '-c',
                          bootstrap, self.fault_root, action, json.dumps(worker)])
        self.wait(lambda: self.fault_status(container).get('armed.json'), 10)

    def observe_pending_cleanup(self, started, before, peer):
        family = self.active_fault['family']
        def healthy_during_cleanup():
            failed = self.peer_file(peer, 'failed.json')
            if failed:
                raise RuntimeError('Pending-cleanup fixture failed: ' + str(failed))
            state, = self.engine_json('container', 'inspect', started['provider']['Id'])
            if not state['State']['Running']:
                raise RuntimeError('Provider exited while original scientific cleanup remained pending')
            status = self.handoff_status(started['provider'])
            return status if 'healthy-during-cleanup.json' in status else None
        status = self.wait(healthy_during_cleanup, 30)
        proof = status['healthy-during-cleanup.json']
        requested = status['cleanup-requested.json']
        original, = before[family + '-runner']['workers']
        if (proof['held']['pid'] != original['pid'] or proof['operation'] != original['operation']
                or requested['operation'] != original['operation'] or requested['settled'] or proof['settled']):
            raise AssertionError('Healthy result did not precede settlement of the original allocation cleanup')
        self.require_comparable_clocks(proof['clock_basis'], proof['held']['clock_basis'])
        self._active_event = {'worker': original, 'at': proof['held']['at'], 'clock_basis': proof['held']['clock_basis']}
        self._active_retirement_not_after = time.monotonic() + 31
        self.write('cleanup-during-healthy.json', status)

    def verify_pending_cleanup(self, status, started, peer):
        marker = 'NMRPeak-private-scientific-diagnostic-canary'
        proof = status['healthy-during-cleanup.json']
        failure = self.peer_file(peer, 'active-failure.json')
        private = status['private-channel-failure.json']
        retired = status['retirement.json']
        target = started[self.active_fault['family'] + '-runner']
        result = self.run_command([*self.docker, 'exec', target['Id'], 'python', '-I', '-B', '-c',
            "from pathlib import Path; print(Path('/run/nmrpeak/qualification-close/closed.json').read_text())"])
        closed = json.loads(result.stdout)
        if (closed['pid'] != proof['held']['pid'] or closed['at'] < proof['at']
                or retired['observed_at'] - status['cleanup-requested.json']['at'] > 31
                or failure['failure_code'] != 'scientific_failed' or failure['attempt_ref'] != retired['attempt_ref']
                or private['attempt_ref'] != retired['attempt_ref'] or private['wire_message'] != marker
                or marker in failure['failure_message']):
            raise AssertionError('Pending cleanup lost its scientific outcome, disclosure boundary or original owner')
        ready = self.peer_file(peer, 'ready.json')
        healthy = 'chf' if self.active_fault['family'] == 'hf' else 'hf'
        announcements = self.peer_file(peer, 'announcements.json')
        withdrawn = [row for row in announcements if row['at'] >= private['at']
                     and row['kinds'] == [ready['analysis_kinds'][healthy]]]
        if not withdrawn or withdrawn[0]['at'] - private['at'] > 10:
            raise AssertionError('Scientific failure did not withdraw its offering within the selected allowance')
        self.write('cleanup-finished.json', {'closed': closed, 'proof': proof, 'failure': failure,
            'retirement': retired, 'withdrawal_seconds': withdrawn[0]['at'] - private['at']})

    def release_startup_fault(self, container):
        self.run_command([*self.docker, 'exec', container['Id'], 'python', '-P', '-B', '-c',
            'import pathlib,sys; p=pathlib.Path(sys.argv[1]); (p/"release").touch() if p.is_dir() else None',
            self.fault_root])

    def verify_healthy_service(self, result, peer_ready, injected):
        self.require_comparable_clocks(peer_ready['clock_basis'], injected['clock_basis'])
        fault = self.startup_fault or self.active_fault or self.idle_fault
        family = fault['family']
        healthy = 'chf' if family == 'hf' else 'hf'
        expected = {job for job in fault['baseline_route_seconds']
                    if job.startswith('job:' + healthy + '-')}
        started = {job for job in result['started'] if self.active_fault is None or job.startswith('job:' + healthy + '-')}
        if set(result['reports']) != expected or started != expected:
            raise AssertionError('Startup fault must allow only the healthy original three-job history')
        kinds = {peer_ready['analysis_kinds'][healthy]}
        if (not result['announcements'] or (self.active_fault is None and self.idle_fault is None
                and any(set(row['kinds']) != kinds for row in result['announcements']))):
            raise AssertionError('Startup fault was not held before the unavailable offering could be announced')
        measurements = {}
        for job, report in result['reports'].items():
            reads = [call['at'] for call in result['calls'] if call['method'] == 'GET'
                     and call['target'] == '/provider/v1/execution-attempts/' + report['attempt']
                     and report['started_at'] <= call['at'] <= report['at']]
            if not reads:
                raise AssertionError('Healthy execution lacked observable Attempt control reads')
            boundaries = [report['started_at'], *reads, report['at']]
            control_gap = max(later - earlier for earlier, later in zip(boundaries, boundaries[1:]))
            overhead = (report['start_to_local_acceptance_seconds']
                        - fault['baseline_route_seconds'][job])
            if control_gap > 4 or overhead > 10:
                raise AssertionError('Healthy service exceeded its preselected control or fault-overhead budget')
            if report['started_at'] < injected['at']:
                raise AssertionError('Healthy calculation began before startup injection was confirmed')
            measurements[job] = {'control_gap_seconds': control_gap, 'fault_overhead_seconds': overhead}
        self.write('healthy-service.json', {'measurements': measurements, 'baseline': fault,
                                           'observed_at': time.monotonic()})

    @staticmethod
    def require_comparable_clocks(first, second):
        def monotonic_offset(clock):
            rows = [row.split() for row in clock['offsets'].splitlines() if row.split()[:1] == ['monotonic']]
            if len(rows) != 1 or len(rows[0]) != 3:
                raise AssertionError('Kernel monotonic offset observation is incomplete or ambiguous')
            return tuple(int(value) for value in rows[0][1:])
        if first['boot_id'] != second['boot_id'] or monotonic_offset(first) != monotonic_offset(second):
            raise AssertionError('Cannot compare startup events without a common kernel boot and clock offsets')

    def verify_baseline_profile(self, rendered, peer):
        baseline = json.loads((self.baseline_directory / 'compose.json').read_text())
        fields = ('cpus', 'mem_limit', 'memswap_limit', 'pids_limit', 'environment', 'entrypoint', 'command')
        for role in ('provider', 'hf-runner', 'chf-runner'):
            original = {key: baseline['services'][role].get(key) for key in fields}
            current = {key: rendered['services'][role].get(key) for key in fields}
            if (self.active_fault is not None or self.idle_fault is not None) and role == 'provider':
                stopped = json.loads((self.baseline_directory / 'stopped.json').read_text())
                target_arguments = (['--family', self.idle_fault['family']] if self.idle_fault is not None
                                    else ['--job', self.handoff_job])
                mode = ('idle' if self.idle_fault is not None else
                        'cleanup' if self.active_fault['action'] == 'cleanup' else 'active')
                if (original['entrypoint'] is not None
                        or stopped['provider']['Config']['Entrypoint'] != ['python', '-m', 'nmrpeak_provider.provider_main']
                        or current['entrypoint'] != ['python', '-P', '-B', '/run/qualification/handoff_fault.py',
                            '--root', self.handoff_root, *target_arguments, '--mode', mode]):
                    raise AssertionError('Active-fault baseline must differ only by the explicit installed-service wrapper')
                current['entrypoint'] = original['entrypoint']
            if original != current:
                raise AssertionError('Fault baseline resource, numerical environment or execution profile differs')
        records = {}
        for name in ('scientific-profile.json', 'selected-inputs.json', 'expected-references.json'):
            original = json.loads((self.baseline_directory / 'fixture-artifacts' / name).read_text())
            current = self.peer_file(peer, name)
            if current != original:
                raise AssertionError('Fault baseline scientific/observation profile or inputs differ: ' + name)
            records[name] = current
        self.write('baseline-comparison.json', records)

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
            peer_ready = self.wait(lambda: self.peer_file(peer, 'ready.json'),
                                   min(30, max(0, campaign_not_after - time.monotonic())))
            if self.active_fault is not None or self.idle_fault is not None:
                self.verify_baseline_profile(rendered, peer)
            if self.startup_fault is not None:
                self.verify_baseline_profile(rendered, peer)
                self.compose_run('up', '-d', '--pull', 'never', 'hf-runner', 'chf-runner')
                target = self.containers()[self.startup_fault['family'] + '-runner']
                self.arm_worker_fault(target)
                self.require_comparable_clocks(peer_ready['clock_basis'],
                                              self.fault_status(target)['armed.json']['clock_basis'])
            startup_at = time.monotonic()
            self.compose_run('up', '-d', '--pull', 'never', 'hf-runner', 'chf-runner', 'provider')
            started = self.containers()
            if self.startup_fault is not None and started[self.startup_fault['family'] + '-runner']['Id'] != target['Id']:
                raise AssertionError('Compose replaced the runner that owns the original startup observer')
            self.write('started.json', started)
            def ready():
                state, = self.engine_json('container', 'inspect', started['provider']['Id'])
                if not state['State']['Running']:
                    raise RuntimeError('Actual provider exited before readiness; inspect retained provider.log')
                return self.run_command([*self.docker, 'exec', started['provider']['Id'], 'python', '-I', '-B', '-c',
                    "from pathlib import Path; print(int(Path('/run/nmrpeak-provider/ready').is_file()))"]).stdout.strip() == '1'

            self.wait(ready, min(240, max(0, campaign_not_after - time.monotonic())))
            ready_at = time.monotonic()
            self.write('service-startup.json', {'started_at': startup_at, 'ready_at': ready_at,
                                              'observed_startup_seconds': ready_at - startup_at})
            if ready_at - startup_at > 240:
                raise AssertionError('Installed service readiness exceeded its preselected startup allowance')
            injected = None
            if self.startup_fault is not None:
                injected = self.wait(lambda: self.fault_status(target).get('injected.json'), 10)
            def expected_workers(role):
                if (self._idle_death is not None and self.idle_fault is not None
                        and role == self.idle_fault['family'] + '-runner'):
                    return 0
                if self._active_event is not None and role == self.active_fault['family'] + '-runner':
                    return 0
                if self._handoff_death is not None and role == self.handoff_family + '-runner':
                    return 0
                return (0 if self.startup_fault is not None and self.startup_fault['action'] == 'kill'
                        and role == self.startup_fault['family'] + '-runner' else 1)
            before = {role: self.runtime_probe(started[role], scientific=role != 'provider',
                                               expected_workers=expected_workers(role))
                      for role in ('provider', 'hf-runner', 'chf-runner')}
            self.write('ready-runtime.json', before)
            if injected is not None and self.startup_fault['action'] == 'hold':
                if before[self.startup_fault['family'] + '-runner']['workers'] != [injected['worker']]:
                    raise AssertionError('Startup hold no longer belongs to the sampled original worker')
            if self.idle_fault is not None:
                self.fault_idle_worker(started, before, peer, peer_ready)
            self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-I', '-B', '-c',
                "from pathlib import Path; Path('/fixture-state/release-jobs').touch()"])
            if self.handoff_family is not None:
                self.kill_after_capture(started, before, peer)
            if self.delivery_family is not None:
                self.release_lost_ack(started, peer)
            if self.active_fault is not None:
                if self.active_fault['action'] == 'cleanup':
                    self.observe_pending_cleanup(started, before, peer)
                else:
                    self.fault_active_science(started, before, peer)

            def completed():
                failed = self.peer_file(peer, 'failed.json')
                if failed:
                    raise RuntimeError('Fixture rejected the actual service output: ' + str(failed))
                state, = self.engine_json('container', 'inspect', started['provider']['Id'])
                if not state['State']['Running']:
                    raise RuntimeError('Actual provider exited before the selected calculations completed')
                return self.peer_file(peer, 'passed.json')

            if self.startup_fault is not None:
                def healthy_completed():
                    self.fault_status(target)
                    completed()
                    return self.peer_file(peer, 'healthy-passed.json')
                healthy = self.wait(healthy_completed, max(0, campaign_not_after - time.monotonic()))
                self.verify_healthy_service(healthy, peer_ready, injected)
                if self.startup_fault['action'] == 'hold':
                    self.release_startup_fault(target)
                    self.wait(lambda: self.fault_status(target).get('finished.json'), 10)
                    resumed = self.fault_status(target).get('resumed.json')
                    if resumed is None or resumed.get('original_already_dead') or resumed['worker'] != injected['worker']:
                        raise AssertionError('Startup release did not resume the original held worker')
                    if resumed['last_stopped_at'] < max(report['at'] for report in healthy['reports'].values()):
                        raise AssertionError('Original worker was not observed stopped through healthy completion')

            self.write('result.json', self.wait(completed, max(0, campaign_not_after - time.monotonic())))
            if self.idle_fault is not None:
                healthy = self.peer_file(peer, 'healthy-passed.json')
                self.verify_healthy_service(healthy, peer_ready, self._idle_death)
                self.verify_idle_history(started, peer, healthy)
            if self.active_fault is not None:
                healthy = self.peer_file(peer, 'healthy-passed.json')
                self.verify_healthy_service(healthy, peer_ready, self._active_event)
                target = started[self.active_fault['family'] + '-runner']
                if self.active_fault['action'] == 'hold':
                    self.fault_status(target)
                    self.release_startup_fault(target)
                    self.wait(lambda: self.fault_status(target).get('finished.json'), 10)
                    observed = self.fault_status(target)
                    resumed = observed.get('resumed.json')
                    if (resumed is None or resumed.get('original_already_dead')
                            or resumed['worker'] != self._active_event['worker']
                            or resumed['last_stopped_at'] < max(row['at'] for row in healthy['reports'].values())):
                        raise AssertionError('Original worker was not alive and stopped throughout healthy completion')
                    self.write('active-hold-finished.json', observed)
                def retired_active():
                    status = self.handoff_status(started['provider'])
                    ready = 'retirement.json' in status
                    if self.active_fault['action'] == 'hold':
                        ready = ready and 'unknown.json' in status
                    return status if ready else None
                status = self.wait(retired_active, max(0, self._active_retirement_not_after - time.monotonic()))
                retired = status['retirement.json']
                if (retired['operation'] != self._active_event['worker']['operation'] or not retired['settled']
                        or not retired['scratch_released'] or retired['returncode'] is None
                        or retired['available'] or status['generation_submissions'] != [{
                            'job_ref': self.handoff_job, 'attempt_ref': retired['attempt_ref']}]):
                    raise AssertionError('Active child death lacks original submission and confirmed native retirement')
                if self.active_fault['action'] == 'kill':
                    if (retired['returncode'] != -signal.SIGKILL
                            or not any(failure['phase'] == 'worker' for failure in retired['failures'])):
                        raise AssertionError('Active kill did not retain its confirmed unexpected worker death')
                    failure = self.wait(lambda: self.peer_file(peer, 'active-failure.json'),
                                        max(0, self._active_retirement_not_after - time.monotonic()))
                    if failure != {'job_ref': self.handoff_job, 'attempt_ref': retired['attempt_ref'],
                                   'failure_code': 'worker_crashed'}:
                        raise AssertionError('Confirmed worker death did not deliver its original Attempt failure')
                elif self.active_fault['action'] == 'hold':
                    unknown = status['unknown.json']
                    if (unknown['job_ref'] != self.handoff_job or unknown['attempt_ref'] != retired['attempt_ref']
                            or unknown['reason_type'] != 'AnalysisOutcomeUnresolved' or not unknown['shutdown_ready']
                            or unknown['cause_type'] != 'RemoteScienceError' or retired['original_exit'] is not None
                            or any(row['job_ref'] == self.handoff_job for row in self.accepted_handoffs(peer))):
                        raise AssertionError('Unresponsive science did not retain its original unresolved Attempt')
                else:
                    self.verify_pending_cleanup(status, started, peer)
                self.write('active-finished.json', status)
            if self.delivery_family is not None:
                self.verify_lost_ack(started['provider'], peer)
            if self.handoff_family is not None:
                def retired():
                    status = self.handoff_status(started['provider'])
                    return status if 'retirement.json' in status else None
                status = self.wait(retired, max(0, self._handoff_withdrawal_not_after - time.monotonic()))
                self.write('handoff-finished.json', status)
                held = status['held.json']
                retirement = status['retirement.json']
                if (retirement['attempt_ref'] != held['attempt_ref']
                        or retirement['operation'] != self._handoff_death['worker']['operation']
                        or not retirement['settled'] or not retirement['scratch_released']
                        or retirement['returncode'] != -signal.SIGKILL or retirement['available']
                        or not retirement['analysis_cleanup_failure']
                        or not any(failure['phase'] == 'worker' for failure in retirement['failures'])):
                    raise AssertionError('Post-capture death lacks owner-bound retirement and retained cleanup evidence')
                delivered = self.peer_file(peer, 'reports.json')[self.handoff_job]
                if delivered['attempt'] != held['attempt_ref'] or delivered['sha256'] != held['content_sha256']:
                    raise AssertionError('Delivered report differs from the service-owned report before child death')
                if status['generation_submissions'] != [{'job_ref': self.handoff_job, 'attempt_ref': held['attempt_ref']}]:
                    raise AssertionError('Handoff fault repeated scientific submission or changed its Attempt')
                program = '''import base64,json,pathlib,sys
from provider_core.validation.upstream.nmr.v1.attempt_request import read_complete_body
held=json.loads(sys.argv[1])
rows=[json.loads(line) for line in pathlib.Path('/fixture-state/handoffs.jsonl').read_text().splitlines()]
row,=(row for row in rows if row['job_ref']==held['job_ref'])
schema,content=read_complete_body(base64.b64decode(row['exact_body_base64']),execution_attempt_ref=held['attempt_ref'])
if schema != held['schema_id'] or content != base64.b64decode(held['content_base64']):
    raise AssertionError('Durably handed-off bytes differ from the captured report before worker death')
print(json.dumps({'job_ref':held['job_ref'],'attempt_ref':held['attempt_ref'],'exact_content':True}))
'''
                verified = self.run_command([*self.docker, 'exec', peer['Id'], 'python', '-P', '-B', '-c',
                                             program, json.dumps(held)])
                self.write('handoff-exact-content.json', json.loads(verified.stdout))
                healthy = 'chf' if self.handoff_family == 'hf' else 'hf'
                def withdrawn():
                    announcements = self.peer_file(peer, 'announcements.json') or []
                    return announcements and announcements[-1]['kinds'] == [peer_ready['analysis_kinds'][healthy]]
                self.wait(withdrawn, max(0, self._handoff_withdrawal_not_after - time.monotonic()))
                self.write('handoff-withdrawal.json', {'observed_at': time.monotonic(),
                    'not_after': self._handoff_withdrawal_not_after,
                    'announcements': self.peer_file(peer, 'announcements.json')})
            after = {role: self.runtime_probe(started[role], scientific=role != 'provider',
                                              expected_workers=expected_workers(role))
                     for role in ('provider', 'hf-runner', 'chf-runner')}
            self.write('completed-runtime.json', after)
            for role in ('hf-runner', 'chf-runner'):
                if self.idle_fault is not None and role == self.idle_fault['family'] + '-runner':
                    continue
                if self._active_event is not None and role == self.active_fault['family'] + '-runner':
                    continue
                if self._handoff_death is not None and role == self.handoff_family + '-runner':
                    continue
                if before[role]['workers'] != after[role]['workers']:
                    raise AssertionError('Sampled scientific worker process changed across the request history')
            self.observation_seconds(90)
        except BaseException as cause:
            failures.append(cause)
        try:
            self.stop_and_remove()
        except BaseException as cause:
            failures.append(cause)
        if self.active_fault is not None and self.active_fault['action'] == 'cleanup':
            for name in ('provider.log', 'hf-runner.log', 'chf-runner.log'):
                if 'NMRPeak-private-scientific-diagnostic-canary' in (self.output / name).read_text():
                    failures.append(AssertionError('Private scientific diagnostic reached a service log: ' + name))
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
        if self.active_fault is not None and self.active_fault['action'] == 'cleanup':
            target = owned.get(self.active_fault['family'] + '-runner')
            if target is not None and target['State']['Running']:
                try:
                    self.run_command([*self.docker, 'exec', target['Id'], 'python', '-I', '-B', '-c',
                        "from pathlib import Path; p=Path('/run/nmrpeak/qualification-close'); "
                        "(p/'release').touch() if p.is_dir() and not (p/'release').exists() else None"])
                except BaseException as cause:
                    failures.append(cause)
        if self.delivery_family is not None and 'fixture' in owned and owned['fixture']['State']['Running']:
            try:
                self.run_command([*self.docker, 'exec', owned['fixture']['Id'], 'python', '-I', '-B', '-c',
                                  "from pathlib import Path; Path('/fixture-state/release-ack').touch()"])
            except BaseException as cause:
                failures.append(cause)
        intent_path = self.output / 'startup-fault-intent.json'
        if intent_path.is_file():
            try:
                intent = json.loads(intent_path.read_text())
                target, = (row for row in owned.values() if row['Id'] == intent['container_id'])
                self.release_startup_fault(target)
                self.wait(lambda: self.fault_status(target, check=False).get('finished.json'), 10)
                status = self.fault_status(target, check=False)
                if 'failed.json' in status:
                    failures.append(RuntimeError('Startup observer ended with retained failure: ' + str(status['failed.json'])))
            except BaseException as cause:
                failures.append(cause)
        for service in ('provider', 'hf-runner', 'chf-runner', 'fixture', 'initializer'):
            if service not in owned:
                continue
            identity = owned[service]['Id']
            try:
                stop_started = time.monotonic()
                if service == 'provider' and self.idle_fault is not None:
                    self._idle_stop_at = stop_started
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
                    if self.idle_fault is not None and (self.output / 'idle-history.json').is_file():
                        self.verify_idle_retirement(owned[self.idle_fault['family'] + '-runner'])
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
        if 'fixture' in stopped:
            try:
                self.run_command([*self.docker, 'cp', stopped['fixture']['Id'] + ':/fixture-state/.',
                                  str(self.output / 'fixture-artifacts')])
                if self.delivery_family is not None:
                    artifacts = self.output / 'fixture-artifacts'
                    closed = json.loads((artifacts / 'inbox-closed.json').read_text())
                    if closed['failed'] or (artifacts / 'failed.json').exists():
                        failures.append(RuntimeError('Delivery inbox retained an asynchronous callback or transport failure'))
            except BaseException as cause:
                failures.append(cause)
        if failures:
            raise BaseExceptionGroup('Original fixture stop failures; retain resources', failures)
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
    parser.add_argument('--startup-fault', choices=('none', 'hf-hold', 'chf-hold', 'hf-kill', 'chf-kill'), default='none')
    parser.add_argument('--baseline', default='')
    parser.add_argument('--handoff-kill', choices=('none', 'hf', 'chf'), default='none')
    parser.add_argument('--delivery-loss', choices=('none', 'hf', 'chf'), default='none')
    parser.add_argument('--idle-kill', choices=('none', 'hf', 'chf'), default='none')
    parser.add_argument('--active-fault', choices=('none', 'hf-kill', 'chf-kill', 'hf-hold', 'chf-hold',
                                                  'hf-cleanup', 'chf-cleanup'), default='none')
    args = parser.parse_args()
    owner = LocalServiceQualification(args)
    def stop(_number, _frame):
        owner._stop_requested = True
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, stop)
    owner.execute()


if __name__ == '__main__':
    main()
