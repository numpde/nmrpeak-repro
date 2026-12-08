"""Project Peak scientific campaigns and validate retained observations without engine effects."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import signal
import time

from hub.deployment import service_probe
from hub.work import read_record, write_record
from repository_checks.checkpoint import checkpoint_volume_name
from repository_checks.chf_checkpoint import CHF_CHECKPOINT_SPEC
from repository_checks.hf_checkpoint import HF_CHECKPOINT_SPEC


class ScientificEvidence:
    """Keep the scientific/fault assertions independent of the shared lifecycle."""

    def __init__(self, run: Path):
        self.output = run
        self.repo = run / 'inputs/repository'
        self.campaign = read_record(run / 'campaign.json')

        for (name, value) in self.campaign.items():
            setattr(self, name, value)

        self.env = self.campaign['environment']

        self.baseline_directory = (
            Path(self.campaign['baseline_directory']) if self.campaign['baseline_directory'] else None
        )

        state_path = run / 'campaign-state.json'
        self.state = read_record(state_path) if state_path.is_file() else {}

        for (name, value) in self.state.items():
            setattr(self, name, value)

    def write(self, name, value):
        write_record(self.output / name, value)

    def peer_file(self, name):
        return read_record(self.output / 'observed-peer.json').get(name)

    def accepted_handoffs(self):
        return read_record(self.output / 'observed-peer.json')['handoffs']

    def handoff_status(self):
        return read_record(self.output / 'observed-handoff.json')

    def expected_exit_status(self, role):
        if (role == 'provider') and (
            (self.kind == 'idle') or ((self.kind == 'active') and (self.action == 'hold'))
        ):
            return 1
        return 0

    def runtime_probe(self, container, *, scientific, expected_workers=1):
        role = container['Config']['Labels']['io.numpde.nmrpeak.scientific-role']
        observed = read_record(self.output / ('observed-runtime-' + role + '.json'))
        resources = observed['resources']
        (quota, period) = (int(value) for value in resources['cpu.max'].split())

        (expected_cpu, expected_memory, expected_pids) = (
            (4, 12 * 1024**3, 256) if scientific else (1, 256 * 1024**2, 64)
        )

        if (
            ((quota / period) != expected_cpu) or
            (int(resources['memory.max']) != expected_memory) or
            (int(resources['memory.swap.max']) != 0) or
            (int(resources['pids.max']) != expected_pids)
        ):
            raise AssertionError('Actual cgroup ceilings differ from the selected qualification budget')

        if scientific and ((len(observed['workers']) != expected_workers) or (observed['interfaces'] != ['lo'])):
            raise AssertionError('Scientific runner differs from its selected original-child and network scope')

        if scientific:
            role = container['Config']['Labels']['io.numpde.nmrpeak.scientific-role'].removesuffix('-runner')
            mounts = {mount['Destination']: mount for mount in container['Mounts']}

            expected_mounts = {
                '/checkpoint',
                '/run/nmrpeak',
                '/run/qualification/observer.py',
                '/run/qualification/startup_fault.py',
            }

            if (self.active_fault is not None) and (role == self.active_fault['family']):
                target = '/opt/nmrpeak/nmrpeak_provider/qualification_fault.py'

                expected_mounts.add(target)

                if (
                    (target not in mounts) or
                    (mounts[target]['RW']) or
                    (mounts[target]['Type'] != 'bind') or
                    (
                        mounts[target]['Source']
                        != str(
                            self.output
                            / 'inputs/repository/tests/installed'
                            / (
                                'pending_cleanup_fault.py'
                                if self.active_fault['action'] == 'cleanup'
                                else 'active_science_fault.py'
                            )
                        )
                    )
                ):
                    raise AssertionError('Active-science fault must grant only the exact read-only test constructor')

            if (
                (set(mounts) != expected_mounts) or
                (mounts['/checkpoint']['RW']) or
                (not mounts['/run/nmrpeak']['RW']) or
                (mounts['/checkpoint']['Name'] != self.env[role.upper() + '_CHECKPOINT_VOLUME']) or
                (mounts['/run/nmrpeak']['Name'] != self.campaign['session_volumes'][role]) or
                (not container['HostConfig']['ReadonlyRootfs'])
            ):
                raise AssertionError('Scientific mounts grant more than the own checkpoint and session')

            expected_keys = {entry.split('=', 1)[0] for entry in container['Config']['Env']} | {'HOSTNAME', 'TMPDIR'}

            for grant in observed['grants']:
                if set(grant['environment_keys']) != expected_keys:
                    raise AssertionError('Scientific worker environment keys differ from its explicit supervisor grants')

        return observed

    def verify_healthy_service(self, result, peer_ready, injected):
        self.require_comparable_clocks(peer_ready['clock_basis'], injected['clock_basis'])
        fault = self.startup_fault or self.active_fault or self.idle_fault
        family = fault['family']
        healthy = 'chf' if family == 'hf' else 'hf'
        expected = {job for job in fault['baseline_route_seconds'] if job.startswith('job:' + healthy + '-')}

        started = {
            job
            for job in result['started']
            if (self.active_fault is None) or job.startswith('job:' + healthy + '-')
        }

        if (set(result['reports']) != expected) or (started != expected):
            raise AssertionError('Startup fault must allow only the healthy original three-job history')

        kinds = {peer_ready['analysis_kinds'][healthy]}

        if (
            (not result['announcements']) or
            (
                (self.active_fault is None) and
                (self.idle_fault is None) and
                any(
                    (set(row['kinds']) != kinds)
                    for row in result['announcements']
                )
            )
        ):
            raise AssertionError('Startup fault was not held before the unavailable offering could be announced')

        measurements = {}

        for (job, report) in result['reports'].items():
            reads = [
                call['at']
                for call in result['calls']
                if
                (call['method'] == 'GET') and
                (call['target'] == ('/provider/v1/execution-attempts/' + report['attempt'])) and
                (report['started_at'] <= call['at'] <= report['at'])
            ]

            if not reads:
                raise AssertionError('Healthy execution lacked observable Attempt control reads')

            boundaries = [report['started_at'], *reads, report['at']]
            control_gap = max((later - earlier) for (earlier, later) in zip(boundaries, boundaries[1:]))
            overhead = report['start_to_local_acceptance_seconds'] - fault['baseline_route_seconds'][job]

            if (control_gap > 4) or (overhead > 10):
                raise AssertionError('Healthy service exceeded its preselected control or fault-overhead budget')

            if report['started_at'] < injected['at']:
                raise AssertionError('Healthy calculation began before startup injection was confirmed')

            measurements[job] = {'control_gap_seconds': control_gap, 'fault_overhead_seconds': overhead}

        self.write(
            'healthy-service.json',
            {'measurements': measurements, 'baseline': fault, 'observed_at': time.monotonic()}
        )

    @staticmethod
    def require_comparable_clocks(first, second):
        def monotonic_offset(clock):
            rows = [row.split() for row in clock['offsets'].splitlines() if row.split()[:1] == ['monotonic']]

            if (len(rows) != 1) or (len(rows[0]) != 3):
                raise AssertionError('Kernel monotonic offset observation is incomplete or ambiguous')

            return tuple(int(value) for value in rows[0][1:])

        if (first['boot_id'] != second['boot_id']) or (monotonic_offset(first) != monotonic_offset(second)):
            raise AssertionError('Cannot compare startup events without a common kernel boot and clock offsets')

    def require_idle_publication(self, status, until):
        events = [row for row in status['idle_events'] if row['event'] == 'hello_ack']
        signal_at = self._idle_death['signal_at']

        if (
            not any(
                    (row['kinds'] and (row['at'] <= signal_at))
                    for row in events
            ) or
            any(
                ((not row['kinds']) and (signal_at <= row['at'] <= until))
                for row in events
            )
        ):
            raise AssertionError('Cannot confirm idle service availability: an accepted nonempty Hello must precede worker loss and remain published until deliberate shutdown')

    def verify_idle_history(self, healthy):
        family = self.idle_fault['family']
        sibling = 'chf' if family == 'hf' else 'hf'
        status = self.handoff_status()

        expected = {
            ('job:' + sibling + '-' + suffix)
            for suffix in ('0-small-structured', '1-medium-structured', '2-small-prose')
        }

        calls = [row for row in status['idle_events'] if row['event'] == 'submission']
        generations = [row['job_ref'] for row in calls if row['generation']]
        handoffs = self.accepted_handoffs()

        if (
            (set(healthy['started']) != expected) or
            (len(generations) != 3) or
            (set(generations) != expected) or
            any(
                (row['runner_ref'] != ('nmrpeak_' + sibling + '_v1'))
                for row in calls
            ) or
            any(
                (row['started_at'] < self._idle_ack['at'])
                for row in healthy['reports'].values()
            ) or
            (len(handoffs) != 3) or
            ({
                row['job_ref']
                for row in handoffs
            } != expected)
        ):
            raise AssertionError('Idle exit created a target Attempt, replay or handoff, or preceded corrected Hello')

        self.require_idle_publication(status, time.monotonic())
        self.write('idle-history.json', {'events': status['idle_events'], 'healthy': healthy})

    def verify_idle_retirement(self):
        status = read_record(self.output / 'observed-idle-retirement.json')

        self.require_idle_publication(status, self._idle_stop_at)

        withdrawals = [
            row
            for row in status['idle_events']
            if (row['event'] == 'hello_ack') and (not row['kinds'])
        ]

        if (len(withdrawals) != 1) or (withdrawals[0]['at'] < self._idle_stop_at):
            raise AssertionError('Cannot confirm deliberate provider withdrawal: exactly one accepted empty Hello must follow the shutdown request')

        (retired,) = [row for row in status['idle_events'] if row['event'] == 'retired']
        allocation = self._idle_initial['allocations']['nmrpeak_' + self.idle_fault['family'] + '_v1']

        expected = {
            'role': 'nmrpeak_' + self.idle_fault['family'] + '_v1',
            'generation': allocation['generation'],
            'operation': allocation['operation'],
            'returncode': -signal.SIGKILL,
        }

        if (
            (retired['operation'] != self._idle_death['worker']['operation']) or
            (retired['original_exit'] != expected) or
            (retired['returncode'] != (-signal.SIGKILL)) or
            (not retired['settled']) or
            (not retired['scratch_released']) or
            not any((failure['phase'] == 'worker') for failure in retired['failures']) or
            ((retired['at'] - retired['requested_at']) > 31)
        ):
            raise AssertionError('Idle worker native retirement lost original evidence or exceeded cleanup allowance')

        reports = [line for line in (self.output / 'provider.log').read_text().splitlines()
                   if 'Provider failure: ' in line]
        if (len(reports) != 1) or ('RemoteScienceError' not in reports[0]):
            raise AssertionError('Cannot confirm idle shutdown: the settled worker failure lacks its provider report')

        self.write('idle-retirement.json', {'stop_intent_at': self._idle_stop_at, **status})

    def verify_lost_ack(self):
        client = self.handoff_status()
        events = client['delivery_events']
        accepted = [event for event in events if event['event'] == 'accepted']
        receipt = self.peer_file('ack-dropped.json')['receipt']
        rows = self.accepted_handoffs()
        target_rows = [row for row in rows if row['job_ref'] == self.handoff_job]
        result = self.peer_file('passed.json')

        if (
            (len(accepted) != 1) or
            (accepted[0]['receipt'] != receipt) or
            (len([
                event
                for event in events
                if event['event'] == 'submit'
            ]) != 2) or
            any(
                (
                    (event['attempt_ref'] != receipt['execution_attempt_ref']) or
                    (event['body_sha256'] != receipt['body_sha256'])
                )
                for event in events
            ) or
            (
                client['generation_submissions']
                != [{'job_ref': self.handoff_job, 'attempt_ref': receipt['execution_attempt_ref']}]
            ) or
            (len(target_rows) != 2) or
            (len({
                row['exact_body_base64']
                for row in target_rows
            }) != 1) or
            (len(result['queue_rows']) != 6) or
            ({
                row['job_ref']
                for row in result['queue_rows']
            } != set(result['reports']))
        ):
            raise AssertionError('Lost-ACK recovery changed science, report bytes or durable queue identity')

        self.write(
            'delivery-finished.json',
            {'client': client, 'receipt': receipt, 'target_handoffs': target_rows, 'queue_rows': result['queue_rows']},
        )

    def verify_baseline_profile(self, rendered):
        baseline = json.loads((self.baseline_directory / 'compose.json').read_text())
        fields = ('cpus', 'mem_limit', 'memswap_limit', 'pids_limit', 'environment', 'entrypoint', 'command')

        for role in ('provider', 'hf-runner', 'chf-runner'):
            original = {key: baseline['services'][role].get(key) for key in fields}
            current = {key: rendered['services'][role].get(key) for key in fields}

            if ((self.active_fault is not None) or (self.idle_fault is not None)) and (role == 'provider'):
                stopped = json.loads((self.baseline_directory / 'stopped.json').read_text())

                target_arguments = (
                    ['--family', self.idle_fault['family']]
                    if self.idle_fault is not None
                    else ['--job', self.handoff_job]
                )

                mode = (
                    'idle'
                    if self.idle_fault is not None
                    else 'cleanup'
                    if self.active_fault['action'] == 'cleanup'
                    else 'active'
                )

                if (
                    (original['entrypoint'] is not None) or
                    (
                        stopped['provider']['Config']['Entrypoint']
                        != ['python', '-m', 'nmrpeak_provider.provider_main']
                    ) or
                    (
                        current['entrypoint']
                        != [
                            'python',
                            '-P',
                            '-B',
                            '/run/qualification/handoff_fault.py',
                            '--root',
                            self.handoff_root,
                            *target_arguments,
                            '--mode',
                            mode,
                        ]
                    )
                ):
                    raise AssertionError('Active-fault baseline must differ only by the explicit installed-service wrapper')

                current['entrypoint'] = original['entrypoint']

            if original != current:
                raise AssertionError('Fault baseline resource, numerical environment or execution profile differs')

        records = {}

        for name in ('scientific-profile.json', 'selected-inputs.json', 'expected-references.json'):
            original = json.loads((self.baseline_directory / 'fixture-artifacts' / name).read_text())
            current = self.peer_file(name)

            if current != original:
                raise AssertionError('Fault baseline scientific/observation profile or inputs differ: ' + name)

            records[name] = current

        self.write('baseline-comparison.json', records)


def plan(arguments) -> None:
    """Bind one campaign to selected build outputs and immutable checkpoint facts."""
    run = arguments.run
    source = run / 'inputs/repository'

    faults = [
        (name, value)
        for (name, value) in (
            ('startup', arguments.startup_fault),
            ('handoff', arguments.handoff_kill),
            ('delivery', arguments.delivery_loss),
            ('active', arguments.active_fault),
            ('idle', arguments.idle_kill),
        )
        if value != 'none'
    ]

    if len(faults) > 1:
        raise ValueError('Select exactly one scientific fault campaign or the normal six-case history')

    owner = 'nmrpeak-science-' + sha256(str(run).encode()).hexdigest()[:12]

    environment = {
        'SCIENTIFIC_TEST_OWNER': owner,
        'SCIENTIFIC_TEST_PROVIDER_REF': 'provider:' + owner,
        'SCIENTIFIC_TEST_SNAPSHOT': str(source),
        'NMRPEAK_TEST_IMAGE': (run / 'inputs/test-image.id').read_text().strip(),
        'IMAGE_PLATFORM': 'linux/amd64',
    }

    selection = {'schema_id': 'nmrpeak.scientific_service_test.v1'}

    for (role, field, checkpoint_spec) in (
        ('provider', 'PROVIDER_IMAGE_REF', None),
        ('hf-runner', 'HF_RUNNER_IMAGE_REF', HF_CHECKPOINT_SPEC),
        ('chf-runner', 'CHF_RUNNER_IMAGE_REF', CHF_CHECKPOINT_SPEC),
    ):
        image = (run / ('inputs/' + role + '.id')).read_text().strip()
        environment[field] = image

        if checkpoint_spec is not None:
            family = role.removesuffix('-runner')

            release = read_record(
                source / checkpoint_spec.release_directory / ('nmrpeak-zenodo-19122815-' + family + '.json')
            )

            checksum = release['checkpoint']['sha256']
            environment[family.upper() + '_CHECKPOINT_VOLUME'] = checkpoint_volume_name(checkpoint_spec, checksum)

            selection[family] = {
                'checkpoint': checksum,
                'source_closure': release['source_closure_sha256'],
                'decode_policy': release['decode_policy_id'],
                'input_id': image,
            }

    campaign = {
        'owner': owner,
        'environment': environment,
        'startup_fault': None,
        'active_fault': None,
        'idle_fault': None,
        'handoff_family': None,
        'delivery_family': None,
        '_handoff_death': None,
        '_idle_death': None,
        '_active_event': None,
        'baseline_directory': '',
        'fault_root': '/tmp/' + owner + '-startup-fault',
        'handoff_root': '/tmp/' + owner + '-handoff',
        'handoff_job': None,
        'kind': 'normal',
        'family': '',
        'action': '',
    }

    services = {}

    if faults:
        (kind, requested) = faults[0]
        (family, _, action) = requested.partition('-')

        campaign.update(kind=kind, family=family, action=action)

        if kind in ('startup', 'active', 'idle'):
            if not arguments.baseline:
                raise ValueError('Scientific sibling faults require an explicit qualified normal baseline result')

            baseline_path = arguments.baseline.resolve(strict=True)
            baseline = read_record(baseline_path)
            stopped = read_record(baseline_path.with_name('stopped.json'))

            if (len(baseline['reports']) != 6) or (baseline['model_requests'] != 2):
                raise ValueError('Scientific baseline must contain all six original reports and two prose requests')

            for (role, field) in (
                ('provider', 'PROVIDER_IMAGE_REF'),
                ('hf-runner', 'HF_RUNNER_IMAGE_REF'),
                ('chf-runner', 'CHF_RUNNER_IMAGE_REF'),
            ):
                if stopped[role]['Image'] != environment[field]:
                    raise ValueError('Scientific fault baseline must use the exact selected immutable images')

            fault = {
                'family': family,
                'action': action or 'kill',
                'baseline_route_seconds': {
                    job: report['start_to_local_acceptance_seconds']
                    for (job, report) in baseline['reports'].items()
                },
                'baseline_sha256': sha256(baseline_path.read_bytes()).hexdigest(),
                'baseline_path': str(baseline_path),
            }

            campaign[kind + '_fault'] = fault
            campaign['baseline_directory'] = str(baseline_path.parent)
            selection[kind + '_fault'] = fault

        if kind != 'startup':
            mode = {
                'handoff': 'capture-kill',
                'delivery': 'ack-loss',
                'idle': 'idle',
                'active': 'cleanup' if action == 'cleanup' else 'active',
            }[kind]

            suffix = {
                'capture-kill': '-2-small-prose',
                'ack-loss': '-0-small-structured',
                'active': '-1-medium-structured',
                'cleanup': '-1-medium-structured',
                'idle': '',
            }[mode]

            job = None if kind == 'idle' else 'job:' + family + suffix
            campaign['handoff_job'] = job

            if kind in ('handoff', 'delivery'):
                campaign[kind + '_family'] = family

            target = ['--family', family] if kind == 'idle' else ['--job', job]

            services['provider'] = {
                'entrypoint': [
                    'python',
                    '-P',
                    '-B',
                    '/run/qualification/handoff_fault.py',
                    '--root',
                    campaign['handoff_root'],
                    *target,
                    '--mode',
                    mode,
                ],
                'volumes': [
                    {
                        'type': 'bind',
                        'source': str(source / 'tests/installed/handoff_fault.py'),
                        'target': '/run/qualification/handoff_fault.py',
                        'read_only': True,
                        'bind': {'create_host_path': False},
                    }
                ],
            }

            if kind == 'delivery':
                selection['delivery_loss_family'] = family

            if kind == 'active':
                constructor = 'pending_cleanup_fault.py' if action == 'cleanup' else 'active_science_fault.py'

                services[family + '-runner'] = {
                    'volumes': [
                        {
                            'type': 'bind',
                            'source': str(source / 'tests/installed' / constructor),
                            'target': '/opt/nmrpeak/nmrpeak_provider/qualification_fault.py',
                            'read_only': True,
                            'bind': {'create_host_path': False},
                        }
                    ]
                }

    write_record(run / 'selection.json', selection)
    environment['SCIENTIFIC_TEST_SELECTION_JSON'] = json.dumps(selection)

    write_record(run / 'campaign.json', campaign)
    write_record(run / 'fault-compose.json', {'services': services})

    with (run / 'inputs/campaign.env').open('wb') as stream:
        for (name, value) in environment.items():
            stream.write((name + '=' + value).encode() + b'\0')

    for name in ('kind', 'family', 'action', 'fault_root', 'handoff_root', 'handoff_job', 'owner'):
        (run / ('inputs/campaign-' + name)).write_text(str(campaign[name] or '') + '\n')


def project(run: Path, role: str) -> None:
    """Retain the declared role grants; the fixed Bash recipe supplies its peer namespace."""
    rendered = read_record(run / 'compose.json')
    anchor = read_record(run / 'inputs/volume-anchor.json')
    aliases = {mount['Destination']: mount['Name'] for mount in anchor['Mounts'] if mount['Type'] == 'volume'}

    volume_paths = {
        'fixture-state': '/fixture-state',
        'fixture-config': '/fixture-config',
        'fixture-interpreter': '/fixture-interpreter',
        'fixture-ipc': '/fixture-ipc',
        'provider-lifetime': '/lifetime',
        'hf-session': '/hf-session',
        'chf-session': '/chf-session',
    }

    for (volume, path) in volume_paths.items():
        rendered['volumes'][volume] = {'name': aliases[path], 'external': True}

    for lane in ('hf', 'chf'):
        rendered['volumes'][lane + '-checkpoint']['external'] = True

    service = rendered['services'][role]

    for (helper_name, target) in (
        ('scientific_service_observer.py', 'observer.py'),
        ('startup_fault.py', 'startup_fault.py'),
    ):
        (
            service
            .setdefault('volumes', [])
            .append(
                {
                    'type': 'bind',
                    'source': str(run / 'inputs/repository/tests/installed' / helper_name),
                    'target': '/run/qualification/' + target,
                    'read_only': True,
                    'bind': {'create_host_path': False},
                }
            )
        )

    image_path = 'inputs/test-image.json' if role in ('fixture', 'initializer') else 'inputs/' + role + '.image.json'
    image = read_record(run / image_path)
    campaign = read_record(run / 'campaign.json')
    campaign['session_volumes'] = {lane: aliases['/' + lane + '-session'] for lane in ('hf', 'chf')}

    write_record(run / 'campaign.json', campaign)

    service_probe(
        rendered,
        role,
        image,
        run / ('inputs/' + role),
        None,
        service.get('volumes', []),
        include_devices=True,
        readonly_mounts=False,
    )


def require_condition(accepted: bool, message: str) -> None:
    if not accepted:
        raise AssertionError(message)


def admission(run: Path, stage: str) -> None:
    """Check the named scientific boundary using only retained observations."""
    evidence = ScientificEvidence(run)
    peer_path = run / 'observed-peer.json'
    peer = read_record(peer_path) if peer_path.is_file() else {}
    handoff_path = run / 'observed-handoff.json'
    handoff = read_record(handoff_path) if handoff_path.is_file() else {}
    fault_path = run / 'observed-fault.json'
    fault = read_record(fault_path) if fault_path.is_file() else {}
    campaign = evidence.campaign
    family = campaign['family']
    state = evidence.state

    if peer.get('failed.json'):
        raise AssertionError('Scientific fixture rejected the service result: ' + str(peer['failed.json']))

    if fault.get('failed.json'):
        raise AssertionError('Scientific fault observer rejected its original worker: ' + str(fault['failed.json']))

    if stage == 'installed':
        installations = [
            read_record(run / ('inputs/installed-' + role + '.json'))
            for role in ('provider', 'hf-runner', 'chf-runner')
        ]

        parent = installations[0]

        require_condition(
            all(
                (
                    (item['sdk_members'] == parent['sdk_members']) and
                    (item['sdk_archive'] == parent['sdk_archive']) and
                    (not item['model_stack_imported'])
                )
                for item in installations
            ),
            'Scientific roles do not import one coherent installed SDK without loading models',
        )

        memory = read_record(run / 'inputs/engine-memory.json')

        require_condition(
            memory['available_bytes'] >= 35165044736,
            'Insufficient engine memory for scientific budget and reserved headroom',
        )
    elif stage == 'baseline':
        if evidence.baseline_directory is not None:
            evidence.verify_baseline_profile(read_record(run / 'compose.json'))
    elif stage in ('before', 'after'):
        containers = read_record(run / 'started.json')
        observations = {}

        for role in ('provider', 'hf-runner', 'chf-runner'):
            withdrawn_family = (
                family
                if (
                    ((campaign['kind'] in ('handoff', 'idle', 'active')) and (stage == 'after')) or
                    ((campaign['kind'] == 'startup') and (campaign['action'] == 'kill'))
                )
                else None
            )

            observations[role] = evidence.runtime_probe(
                containers[role],
                scientific=(role != 'provider'),
                expected_workers=0 if role == (str(withdrawn_family) + '-runner') else 1,
            )

        write_record(run / ('ready-runtime.json' if stage == 'before' else 'completed-runtime.json'), observations)

        if stage == 'after':
            before = read_record(run / 'ready-runtime.json')

            for role in ('hf-runner', 'chf-runner'):
                if role != (str(withdrawn_family) + '-runner'):
                    require_condition(
                        before[role]['workers'] == observations[role]['workers'],
                        'Scientific worker identity changed across the retained request history',
                    )
    elif stage == 'idle-initial':
        ready = peer['ready.json']

        initial = [
            row
            for row in handoff['idle_events']
            if (row['event'] == 'hello_ack') and (set(row['kinds']) == set(ready['analysis_kinds'].values()))
        ][-1]

        require_condition(
            set(initial['allocations']) == {'nmrpeak_hf_v1', 'nmrpeak_chf_v1'},
            'Idle fault did not observe both original initialized allocations',
        )

        require_condition(
            not peer.get('started-attempts.json') and
            (not peer['handoffs']) and
            (not handoff['generation_submissions']),
            'Idle injection must precede every Attempt and scientific submission',
        )

        (original,) = read_record(run / 'ready-runtime.json')[family + '-runner']['workers']
        allocation = initial['allocations']['nmrpeak_' + family + '_v1']

        require_condition(
            (allocation['operation'] == original['operation']) and
            (not allocation['analysis_open']) and
            (allocation['retirement_deadline'] is None),
            'Idle fault does not own the original inactive allocation',
        )

        state['_idle_initial'] = initial

        write_record(run / 'inputs/original-worker.json', original)
    elif stage in ('injected', 'idle-injected'):
        injected = fault['injected.json']

        evidence.require_comparable_clocks(peer['ready.json']['clock_basis'], injected['clock_basis'])

        require_condition(
            injected['original_death_observed']
            if (campaign['action'] == 'kill') or (campaign['kind'] in ('handoff', 'idle'))
            else injected['worker'] is not None,
            'Fault injection lacks original-worker identity',
        )

        state[
            {
                'startup': '_startup_injected',
                'handoff': '_handoff_death',
                'idle': '_idle_death',
                'active': '_active_event',
            }[campaign['kind']]
        ] = injected

        if campaign['kind'] in ('handoff', 'active', 'idle'):
            state['_fault_not_after'] = injected.get('signal_at', injected['at']) + 10
            state['_active_retirement_not_after'] = injected['at'] + 31
    elif stage == 'captured':
        held = handoff['held.json']

        require_condition(
            not any(
                (row['job_ref'] == campaign['handoff_job'])
                for row in peer['handoffs']
            ),
            'Captured target report was delivered before the selected handoff fault',
        )

        write_record(run / 'handoff-held.json', held)
    elif stage == 'active-held':
        held = read_record(run / 'observed-active.json')
        (original,) = read_record(run / 'ready-runtime.json')[family + '-runner']['workers']

        require_condition(
            (held['pid'] == original['pid']) and (held['generation'] == 2) and (held['process_state'] == 'T'),
            'Active scientific gate is not the original stopped generation',
        )

        starts = peer['started-attempts.json']

        require_condition(
            (
                handoff['generation_submissions']
                == [{'job_ref': campaign['handoff_job'], 'attempt_ref': starts[campaign['handoff_job']]}]
            ) and
            all(
                job.startswith('job:' + family + '-')
                for job in starts
            ),
            'Active gate repeated science or allowed healthy work before injection',
        )

        write_record(run / 'inputs/original-worker.json', original)
    elif stage == 'withdrawn':
        acknowledged = peer['announcements.json'][-1]
        sibling = 'chf' if family == 'hf' else 'hf'
        expected_kinds = [peer['ready.json']['analysis_kinds'][sibling]]

        require_condition(
            (acknowledged['kinds'] == expected_kinds) and
            any(
                (
                    (row['kinds'] == expected_kinds) and
                    ((state['_fault_not_after'] - 10) <= row['at'] <= state['_fault_not_after'])
                )
                for row in peer['announcements.json']
            ),
            'Fault withdrawal missed its original ten-second offering budget',
        )

        if campaign['kind'] == 'idle':
            death = state['_idle_death']
            initial = state['_idle_initial']
            signal_at = death['signal_at']
            retired_events = [row for row in handoff['idle_events'] if row['event'] == 'withdrawn']
            (fact,) = retired_events

            acks = [
                row
                for row in handoff['idle_events']
                if
                (row['event'] == 'hello_ack') and
                (row['at'] >= signal_at) and
                (row['kinds'] == acknowledged['kinds'])
            ]

            require_condition(bool(acks), 'Idle withdrawal lacks accepted corrected Hello')
            ack = acks[0]
            allocation = initial['allocations']['nmrpeak_' + family + '_v1']
            original = death['worker']

            expected = {
                'role': 'nmrpeak_' + family + '_v1',
                'generation': allocation['generation'],
                'operation': original['operation'],
                'returncode': -signal.SIGKILL,
            }

            require_condition(
                (fact['original_exit'] == expected) and
                (fact['same_cause']) and
                (fact['operation'] == original['operation']) and
                (not fact['analysis_open']) and
                (not fact['retirement_requested']) and
                (fact['retirement_deadline'] is None) and
                (signal_at <= fact['at'] <= ack['at'] <= (signal_at + 10)),
                'Idle withdrawal changed cause identity or spent scientific cleanup allowance',
            )

            state['_idle_ack'] = ack
            evidence._idle_death = death

            evidence.require_idle_publication(handoff, ack['at'])
    elif stage == 'cleanup-pending':
        proof = handoff['healthy-during-cleanup.json']
        requested = handoff['cleanup-requested.json']
        (original,) = read_record(run / 'ready-runtime.json')[family + '-runner']['workers']

        require_condition(
            (proof['held']['pid'] == original['pid']) and
            (proof['operation'] == original['operation'] == requested['operation']) and
            (not proof['settled']) and
            (not requested['settled']),
            'Healthy completion did not precede original scientific cleanup settlement',
        )

        evidence.require_comparable_clocks(proof['clock_basis'], proof['held']['clock_basis'])

        state['_active_event'] = {
            'worker': original,
            'at': proof['held']['at'],
            'clock_basis': proof['held']['clock_basis'],
        }

        state['_active_retirement_not_after'] = time.monotonic() + 31
    elif stage == 'delivery-held':
        dropped = peer['ack-dropped.json']
        retry = peer['ack-retry-held.json']
        receipt = dropped['receipt']
        row = dropped['queue_row']
        next_job = 'job:' + family + '-1-medium-structured'
        identity = {'job_ref': campaign['handoff_job'], 'attempt_ref': receipt['execution_attempt_ref']}
        events = handoff['delivery_events']

        require_condition(
            (retry['receipt'] == receipt) and
            (0 <= retry['since_drop_seconds'] <= 5) and
            (row['state'] == 'pending') and
            (row['body_sha256'] == receipt['body_sha256']) and
            (dropped['next_job_offered']),
            'Lost acknowledgement changed the original durable pending identity',
        )

        require_condition(
            (handoff['generation_submissions'] == [identity]) and
            (next_job not in (peer.get('started-attempts.json') or {})) and
            not any(
                (row['event'] == 'accepted')
                for row in events
            ) and
            any(
                ((row['event'] == 'failed') and (row['exception_type'] == 'DeliveryUnavailable'))
                for row in events
            ) and
            (len([
                row
                for row in events
                if row['event'] == 'submit'
            ]) == 2) and
            all(
                (
                    (row['attempt_ref'] == receipt['execution_attempt_ref']) and
                    (row['body_sha256'] == receipt['body_sha256'])
                )
                for row in events
            ),
            'Unconfirmed delivery advanced science, Attempt or receipt',
        )
    elif stage == 'healthy':
        injected = state.get('_startup_injected') or state.get('_active_event') or state.get('_idle_death')

        evidence.verify_healthy_service(peer['healthy-passed.json'], peer['ready.json'], injected)
    elif stage == 'finished':
        result = peer['passed.json']

        write_record(run / 'result.json', result)

        if campaign['kind'] == 'delivery':
            evidence.verify_lost_ack()
        elif campaign['kind'] == 'idle':
            evidence.verify_idle_history(peer['healthy-passed.json'])
        elif campaign['kind'] in ('active', 'handoff'):
            retired = handoff['retirement.json']
            event = state.get('_active_event') or state['_handoff_death']

            require_condition(
                (retired['operation'] == event['worker']['operation']) and
                (retired['settled']) and
                (retired['scratch_released']) and
                (retired['returncode'] is not None) and
                (not retired['available']),
                'Fault outcome lacks original native settlement and released scientific scratch',
            )

            if campaign['kind'] == 'active':
                require_condition(
                    retired['observed_at'] <= state['_active_retirement_not_after'],
                    'Original scientific retirement exceeded its preselected cleanup allowance',
                )

            expected = [{'job_ref': campaign['handoff_job'], 'attempt_ref': retired['attempt_ref']}]

            require_condition(
                handoff['generation_submissions'] == expected,
                'Fault campaign repeated scientific submission or changed Attempt',
            )

            if campaign['kind'] == 'handoff':
                held = handoff['held.json']
                delivered = peer['reports.json'][campaign['handoff_job']]

                require_condition(
                    (retired['attempt_ref'] == held['attempt_ref']) and
                    (retired['returncode'] == (-signal.SIGKILL)) and
                    any(
                        (row['phase'] == 'cleanup')
                        for row in retired['failures']
                    ) and
                    any(
                        (row['phase'] == 'worker')
                        for row in retired['failures']
                    ) and
                    (delivered['attempt'] == held['attempt_ref']) and
                    (delivered['sha256'] == held['content_sha256']),
                    'Captured success changed after original worker death',
                )
            elif campaign['action'] == 'kill':
                failure = peer['active-failure.json']

                require_condition(
                    (retired['returncode'] == (-signal.SIGKILL)) and
                    any(
                        (row['phase'] == 'worker')
                        for row in retired['failures']
                    ) and
                    (
                        failure
                        == {
                            'job_ref': campaign['handoff_job'],
                            'attempt_ref': retired['attempt_ref'],
                            'failure_code': 'worker_crashed',
                        }
                    ),
                    'Confirmed scientific worker death lost its original Attempt failure',
                )
            elif campaign['action'] == 'hold':
                unknown = handoff['unknown.json']

                require_condition(
                    (unknown['job_ref'] == campaign['handoff_job']) and
                    (unknown['attempt_ref'] == retired['attempt_ref']) and
                    (unknown['reason_type'] == 'AnalysisOutcomeUnresolved') and
                    (unknown['shutdown_ready']) and
                    (unknown['cause_type'] == 'RemoteScienceError') and
                    (retired['original_exit'] is None) and
                    not any(
                        (row['job_ref'] == campaign['handoff_job'])
                        for row in peer['handoffs']
                    ),
                    'Unresponsive scientific work lost its original unresolved Attempt',
                )
            else:
                closed = read_record(run / 'observed-closed.json')
                proof = handoff['healthy-during-cleanup.json']
                private = handoff['private-channel-failure.json']
                failure = peer['active-failure.json']
                marker = 'NMRPeak-private-scientific-diagnostic-canary'

                require_condition(
                    (closed['pid'] == proof['held']['pid']) and
                    (closed['at'] >= proof['at']) and
                    ((retired['observed_at'] - handoff['cleanup-requested.json']['at']) <= 31) and
                    (failure['failure_code'] == 'scientific_failed') and
                    (failure['attempt_ref'] == retired['attempt_ref'] == private['attempt_ref']) and
                    (private['wire_message'] == marker) and
                    (marker not in failure['failure_message']),
                    'Pending cleanup lost its scientific result, disclosure boundary or original owner',
                )
    elif stage == 'resumed':
        resumed = fault['resumed.json']
        injected = state.get('_startup_injected') or state['_active_event']
        healthy = peer['healthy-passed.json']

        require_condition(
            not resumed.get('original_already_dead') and
            (resumed['worker'] == injected['worker']) and
            (resumed['last_stopped_at'] >= max(
                row['at']
                for row in healthy['reports'].values()
            )),
            'Held original worker was replaced or resumed before healthy scientific completion',
        )
    elif stage == 'stop':
        stopped = read_record(run / 'stopped.json')

        require_condition(
            (stopped['provider']['State']['ExitCode'] == evidence.expected_exit_status('provider')) and
            (not stopped['provider']['State']['Running']),
            'Scientific provider did not report its expected campaign shutdown status',
        )

        for role in ('hf-runner', 'chf-runner'):
            observation = read_record(run / ('observed-stop-' + role + '.json'))

            require_condition(
                (not observation['workers']) and (not observation['scratch']),
                'Scientific worker or scratch remained after original provider shutdown',
            )

        if campaign['kind'] == 'idle':
            evidence._idle_stop_at = state['_idle_stop_at']

            evidence.verify_idle_retirement()
    elif stage == 'final':
        stopped = read_record(run / 'stopped.json')

        require_condition(
            all(
                ((not container['State']['Running']) and
                 (container['State']['ExitCode'] == evidence.expected_exit_status(role)))
                for role, container in stopped.items()
            ),
            'Scientific fixture role did not confirm ordinary shutdown',
        )

        if campaign['kind'] == 'delivery':
            closed = read_record(run / 'fixture-artifacts/inbox-closed.json')

            require_condition(
                (not closed['failed']) and not (run / 'fixture-artifacts/failed.json').exists(),
                'Delivery inbox retained an asynchronous callback or transport failure',
            )

        if (campaign['kind'] == 'active') and (campaign['action'] == 'cleanup'):
            for role in ('provider', 'hf-runner', 'chf-runner'):
                require_condition(
                    'NMRPeak-private-scientific-diagnostic-canary' not in (run / (role + '.log')).read_text(),
                    'Private scientific diagnostic reached a public service log',
                )
    elif stage == 'stop-intent':
        state['_idle_stop_at'] = time.monotonic()
    else:
        raise ValueError('Cannot admit an undeclared scientific campaign stage')

    write_record(run / 'campaign-state.json', state)


def pending(run: Path, stage: str) -> None:
    """Return only eligibility for the fixed Bash observation schedule."""
    evidence = ScientificEvidence(run)
    peer = read_record(run / 'observed-peer.json')

    if peer.get('failed.json'):
        raise AssertionError('Scientific fixture failed: ' + str(peer['failed.json']))

    handoff_path = run / 'observed-handoff.json'
    handoff = read_record(handoff_path) if handoff_path.is_file() else {}
    fault_path = run / 'observed-fault.json'
    fault = read_record(fault_path) if fault_path.is_file() else {}

    if fault.get('failed.json'):
        raise AssertionError('Scientific original-worker observer failed: ' + str(fault['failed.json']))

    kind = evidence.campaign['kind']
    family = evidence.campaign['family']
    ready = peer.get('ready.json')

    conditions = {
        'peer': bool(ready),
        'service': bool(ready and peer.get('announcements.json')),
        'armed': 'armed.json' in fault,
        'injected': 'injected.json' in fault,
        'finished': 'finished.json' in fault,
        'captured': 'held.json' in handoff,
        'ack': 'ack-retry-held.json' in peer,
        'cleanup': 'healthy-during-cleanup.json' in handoff,
        'healthy': 'healthy-passed.json' in peer,
        'passed': 'passed.json' in peer,
        'retired': ('retirement.json' in handoff) and
        ((kind != 'active') or (evidence.campaign['action'] != 'hold') or ('unknown.json' in handoff)),
        'idle': bool(
            (ready) and
            any(
                ((row['event'] == 'hello_ack') and (set(row['kinds']) == set(ready['analysis_kinds'].values())))
                for row in handoff.get('idle_events', [])
            )
        ),
        'withdrawn': bool(
            (ready) and
            peer.get('announcements.json') and
            (
                peer['announcements.json'][-1]['kinds'] == [ready['analysis_kinds']['chf' if family == 'hf' else 'hf']]
            )
        ),
    }

    if stage == 'active':
        observation = read_record(run / 'observed-active.json')
        job = evidence.campaign['handoff_job']
        conditions['active'] = bool(
            observation and
            (observation['process_state'] == 'T') and
            (job in peer.get('started-attempts.json', {})) and
            any(row['job_ref'] == job for row in handoff.get('generation_submissions', []))
        )

    if (stage == 'service') and conditions['service']:
        expected = set(ready['analysis_kinds'].values())

        if kind == 'startup':
            expected.discard(ready['analysis_kinds'][family])

        conditions['service'] = (set(peer['announcements.json'][-1]['kinds']) == expected)

    if not conditions[stage]:
        raise SystemExit(3)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest='phase', required=True)
    selection = subparsers.add_parser('plan')

    selection.add_argument('--run', type=Path, required=True)

    selection.add_argument(
        '--startup-fault',
        choices=('none', 'hf-hold', 'chf-hold', 'hf-kill', 'chf-kill'),
        default='none'
    )

    selection.add_argument(
        '--active-fault',
        choices=('none', 'hf-kill', 'chf-kill', 'hf-hold', 'chf-hold', 'hf-cleanup', 'chf-cleanup'),
        default='none',
    )

    for option in ('handoff-kill', 'delivery-loss', 'idle-kill'):
        selection.add_argument('--' + option, choices=('none', 'hf', 'chf'), default='none')

    selection.add_argument('--baseline', type=Path)

    for phase in ('project', 'admit', 'pending', 'collect', 'clock', 'original'):
        command = subparsers.add_parser(phase)

        command.add_argument('run', type=Path)
        command.add_argument('stage')

    arguments = parser.parse_args()

    if arguments.phase == 'plan':
        plan(arguments)
    elif arguments.phase == 'project':
        project(arguments.run, arguments.stage)
    elif arguments.phase == 'admit':
        admission(arguments.run, arguments.stage)
    elif arguments.phase == 'pending':
        pending(arguments.run, arguments.stage)
    elif arguments.phase == 'collect':
        write_record(
            arguments.run / arguments.stage,
            {
                role: read_record(arguments.run / ('inputs/' + role + '.container.json'))
                for role in ('provider', 'hf-runner', 'chf-runner', 'fixture')
            },
        )
    elif arguments.phase == 'original':
        (original,) = read_record(arguments.run / 'ready-runtime.json')[arguments.stage + '-runner']['workers']

        write_record(arguments.run / 'inputs/original-worker.json', original)
    elif arguments.phase == 'clock':
        if arguments.stage == 'startup':
            write_record(arguments.run / 'service-startup.json', {'started_at': time.monotonic()})
        else:
            startup = read_record(arguments.run / 'service-startup.json')
            startup['ready_at'] = time.monotonic()
            startup['observed_startup_seconds'] = startup['ready_at'] - startup['started_at']

            require_condition(
                startup['observed_startup_seconds'] <= 240,
                'Scientific startup exceeded its original allowance'
            )

            write_record(arguments.run / 'service-startup.json', startup)


if __name__ == '__main__':
    main()
