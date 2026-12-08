"""Observe Peak campaign facts and operate only its explicit scientific gates."""

import json
import os
from pathlib import Path
import sys


def runtime() -> None:
    """Sample actual original-child grants inside the selected role namespace."""
    import errno, json, os, pathlib, socket
    import nmrpeak_provider

    root = pathlib.Path('/sys/fs/cgroup')

    resources = {
        name: (root / name).read_text().strip()
        for name in ('cpu.max', 'memory.max', 'memory.swap.max', 'pids.max', 'memory.current', 'memory.peak')
    }

    workers = []
    grants = []

    def credentials(proc):
        fields = dict(line.split(':', 1) for line in proc.joinpath('status').read_text().splitlines())

        return {name: fields[name].split() for name in ('Uid', 'Gid', 'Groups', 'CapEff', 'NoNewPrivs')}

    def namespaces(proc):
        return {name: os.readlink(proc / 'ns' / name) for name in ('user', 'mnt', 'net')}

    for proc in pathlib.Path('/proc').glob('[0-9]*'):
        try:
            argv = proc.joinpath('cmdline').read_bytes().decode().split(chr(0))

            if argv[1:3] == ['-m', 'provider_core.process_worker']:
                workers.append(
                    {
                        'pid': int(proc.name),
                        'operation': argv[argv.index('--operation') + 1],
                        'cgroup': proc.joinpath('cgroup').read_text(),
                        'start_time': proc.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19],
                    }
                )
        except FileNotFoundError:
            continue

    for worker in workers:
        proc = pathlib.Path('/proc') / str(worker['pid'])
        identity = credentials(proc)
        spaces = namespaces(proc)

        if (identity != credentials(pathlib.Path('/proc/self'))) or (spaces != namespaces(pathlib.Path('/proc/self'))):
            raise AssertionError('Access observer does not share scientific worker credentials and namespaces')

        if (
            (identity['Uid'] != (['65532'] * 4)) or
            (identity['Gid'] != (['65532'] * 4)) or
            (identity['NoNewPrivs'] != ['1']) or
            int(identity['CapEff'][0], 16)
        ):
            raise AssertionError('Scientific worker has unexpected effective privileges')

        environment = sorted(
            item.split(b'=', 1)[0].decode()
            for item in proc.joinpath('environ').read_bytes().split(b'\0')
            if item
        )

        descriptors = {entry.name: os.readlink(entry) for entry in proc.joinpath('fd').iterdir()}
        storage = {}

        for (path, limit) in (('/tmp', 2 * 1024**3), ('/dev/shm', 1024**3), ('/run/nmrpeak', 1024**2)):
            filesystem = os.statvfs(path)
            storage[path] = filesystem.f_frsize * filesystem.f_blocks

            if storage[path] != limit:
                raise AssertionError('Scientific writable filesystem differs from its selected size ceiling')

        session_fd = proc.joinpath('cmdline').read_bytes().decode().split(chr(0))
        session_fd = session_fd[session_fd.index('--session-fd') + 1]

        # The worker also creates asyncio's local wakeup socketpair. Check actual
        # socket types rather than pretending every held socket was inherited.
        sockets = [fd for (fd, target) in descriptors.items() if target.startswith('socket:[')]

        unix_inodes = {line.split()[6] for line in proc.joinpath('net/unix').read_text().splitlines()[1:]}

        if (session_fd not in sockets) or any((descriptors[fd][8:-1] not in unix_inodes) for fd in sockets):
            raise AssertionError('Scientific session socket is missing or the worker holds a non-Unix socket')

        denied = {}
        source = pathlib.Path(nmrpeak_provider.__file__).with_name('nmrpeak_science.py')

        for (name, path) in (('checkpoint', '/checkpoint/checkpoint.pt'), ('source', source)):
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CLOEXEC)
            except OSError as error:
                if error.errno not in (errno.EROFS, errno.EACCES):
                    raise

                denied[name] = error.errno
            else:
                os.close(descriptor)
                raise AssertionError('Matched access observer can open read-only scientific material for writing')

        with socket.socket() as connection:
            connection.settimeout(0.25)

            try:
                connection.connect(('192.0.2.1', 9))
            except OSError as error:
                if error.errno != errno.ENETUNREACH:
                    raise

                denied['external_network'] = error.errno
            else:
                raise AssertionError('Scientific namespace allowed an external connection')

        if proc.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19] != worker['start_time']:
            raise AssertionError('Scientific worker changed during grant inspection')

        grants.append(
            {
                'worker': worker,
                'credentials': identity,
                'namespaces': spaces,
                'environment_keys': environment,
                'descriptors': descriptors,
                'storage_bytes': storage,
                'denied_accesses': denied,
                'observer_matches_worker': True,
            }
        )

    print(
        json.dumps(
            {
                'resources': resources,
                'workers': workers,
                'grants': grants,
                'interfaces': sorted(
                    p.name
                    for p in pathlib.Path('/sys/class/net').iterdir()
                ),
            }
        )
    )


def document(path: Path):
    return json.loads(path.read_text()) if path.is_file() else None


def directory(path: Path) -> dict:
    observed = {entry.name: document(entry) for entry in path.glob('*.json')}

    for event_name in ('submissions', 'delivery-events', 'idle-events'):
        event_path = path / (event_name + '.jsonl')

        key = {
            'submissions': 'generation_submissions',
            'delivery-events': 'delivery_events',
            'idle-events': 'idle_events',
        }[event_name]

        observed[key] = (
            [
                json.loads(line)
                for line in event_path.read_text().splitlines()
            ] if event_path.is_file() else []
        )

    return observed


def main() -> None:
    match sys.argv[1:]:
        case ['memory']:
            print(
                json.dumps(
                    {
                        'available_bytes': next(
                            (int(line.split()[1]) * 1024)
                            for line in Path('/proc/meminfo').read_text().splitlines()
                            if line.startswith('MemAvailable:')
                        )
                    }
                )
            )
        case ['initialize']:
            for name in (
                'fixture-state',
                'fixture-config',
                'fixture-interpreter',
                'fixture-ipc',
                'lifetime',
            ):
                fixture_directory = Path('/') / name

                fixture_directory.chmod(0o700)
                os.chown(fixture_directory, 65532, 65532)
        case ['runtime']:
            runtime()
        case ['peer']:
            facts = directory(Path('/fixture-state'))
            handoffs = Path('/fixture-state/handoffs.jsonl')

            facts['handoffs'] = (
                [
                    json.loads(line)
                    for line in handoffs.read_text().splitlines()
                ] if handoffs.is_file() else []
            )

            print(json.dumps(facts))
        case ['handoff', fault_root]:
            print(json.dumps(directory(Path(fault_root))))
        case ['idle-log', log_path]:
            events = [json.loads(line)['nmrpeak_idle_event']
                      for line in Path(log_path).read_text().splitlines()
                      if line.startswith('{"nmrpeak_idle_event":')]
            print(json.dumps({'idle_events': events}))
        case ['fault', fault_root]:
            print(json.dumps(directory(Path(fault_root))))
        case ['active']:
            held = document(Path('/tmp/nmrpeak-active-science/held.json'))

            if held is not None:
                held['process_state'] = (
                    (Path('/proc') / str(held['pid']) / 'stat').read_text().rsplit(')', 1)[1].split()[0]
                )

            print(json.dumps(held))
        case ['touch', marker]:
            allowed = {'release-jobs', 'release-healthy', 'release-ack'}

            if marker not in allowed:
                raise ValueError('Cannot release an undeclared scientific fixture gate')

            (Path('/fixture-state') / marker).touch()
        case ['release-fault', fault_root]:
            root = Path(fault_root)

            if root.is_dir():
                (root / 'release').touch()
        case ['arm', fault_root, action, original_worker]:
            root = Path(fault_root)

            root.mkdir(mode=0o700)
            log = os.open(root / 'observer.log', os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)

            os.dup2(log, 1)
            os.dup2(log, 2)
            os.close(log)

            os.execv(
                sys.executable,
                [
                    sys.executable,
                    '-P',
                    '-B',
                    '/run/qualification/startup_fault.py',
                    '--root',
                    str(root),
                    '--action',
                    action,
                    '--worker-json',
                    original_worker,
                ],
            )
        case ['exact-handoff', held_bytes]:
            import base64
            from provider_core.validation.upstream.nmr.v1.attempt_request import read_complete_body

            held = json.loads(held_bytes)
            rows = [json.loads(line) for line in Path('/fixture-state/handoffs.jsonl').read_text().splitlines()]
            (row,) = (row for row in rows if row['job_ref'] == held['job_ref'])

            (schema, content) = read_complete_body(
                base64.b64decode(row['exact_body_base64']),
                execution_attempt_ref=held['attempt_ref']
            )

            if (schema != held['schema_id']) or (content != base64.b64decode(held['content_base64'])):
                raise AssertionError('Durably handed-off bytes differ from the original captured scientific report')

            print(json.dumps({'exact_content': True, 'job_ref': held['job_ref'], 'attempt_ref': held['attempt_ref']}))
        case ['stop-proof']:
            scratch = Path('/tmp/nmrpeak-native-scratch')

            print(
                json.dumps(
                    {
                        'scratch': [
                            entry.name
                            for entry in scratch.iterdir()
                        ] if scratch.is_dir() else [],
                        'workers': [
                            entry.parent.name
                            for entry in Path('/proc').glob('[0-9]*/cmdline')
                            if entry.read_bytes().split(bytes([0]))[1:3] == [b'-m', b'provider_core.process_worker']
                        ],
                    }
                )
            )
        case ['closed']:
            print(json.dumps(document(Path('/run/nmrpeak/qualification-close/closed.json'))))
        case _:
            raise ValueError('Cannot observe an undeclared scientific campaign phase')


if __name__ == '__main__':
    main()
