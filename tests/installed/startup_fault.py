"""Signal one original SDK worker through a retained pidfd in an owned runner."""

import argparse
import json
import os
from pathlib import Path
import select
import signal
import time


def write(root, name, value):
    temporary = root / (name + '.next')
    temporary.write_text(json.dumps(value, sort_keys=True) + '\n')
    temporary.replace(root / name)


def workers():
    found = []
    for proc in Path('/proc').glob('[0-9]*'):
        try:
            argv = proc.joinpath('cmdline').read_bytes().decode().split(chr(0))
            if argv[1:3] == ['-m', 'provider_core.process_worker']:
                found.append({'pid': int(proc.name), 'operation': argv[argv.index('--operation') + 1],
                    'start_time': proc.joinpath('stat').read_text().rsplit(')', 1)[1].split()[19],
                    'cgroup': proc.joinpath('cgroup').read_text()})
        except FileNotFoundError:
            continue
    return found


def inject(root, action, worker=None):
    if not root.is_dir() or root.is_symlink():
        raise ValueError('Startup observer requires its exclusively provisioned private directory')
    probe = os.pidfd_open(os.getpid())
    try:
        signal.pidfd_send_signal(probe, 0)
    finally:
        os.close(probe)
    if worker is None and workers():
        raise RuntimeError('Cannot arm startup injection after a scientific worker already exists')
    if worker is not None and workers() != [worker]:
        raise RuntimeError('Existing-worker injection does not name the original scientific worker')
    time_namespace = os.readlink('/proc/self/ns/time')
    clock_basis = {'time_namespace': time_namespace,
        'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        'offsets': Path('/proc/self/timens_offsets').read_text()}
    write(root, 'armed.json', {'at': time.monotonic(), 'observer_pid': os.getpid(), 'action': action,
                               'clock_basis': clock_basis})
    deadline = time.monotonic() + 660
    while not (root / 'release').exists():
        selected = workers()
        if worker is not None and selected != [worker]:
            raise RuntimeError('Selected scientific worker changed before its signal')
        if len(selected) > 1:
            raise RuntimeError('Startup injection requires exactly one original scientific worker')
        if selected:
            break
        if time.monotonic() >= deadline:
            raise TimeoutError('Original startup worker did not appear within the observer allowance')
        time.sleep(0.001)
    else:
        write(root, 'cancelled.json', {'at': time.monotonic(), 'cancelled_before_worker': True})
        return
    original, = selected
    descriptor = os.pidfd_open(original['pid'])
    poller = select.poll()
    poller.register(descriptor, select.POLLIN)
    stopped = False
    last_stopped_at = None
    try:
        if workers() != [original] or poller.poll(0):
            raise RuntimeError('Original scientific worker changed before its startup signal')
        write(root, 'selected.json', {'at': time.monotonic(), 'worker': original, 'action': action})
        stopped = action == 'hold'
        signal_at = time.monotonic()
        signal.pidfd_send_signal(descriptor, signal.SIGSTOP if stopped else signal.SIGKILL)
        if action == 'kill':
            if not poller.poll(5000):
                raise TimeoutError('Original killed worker death was not observed through its pidfd')
            write(root, 'injected.json', {'at': time.monotonic(), 'worker': original, 'action': action,
                                          'signal_at': signal_at, 'original_death_observed': True,
                                          'clock_basis': clock_basis})
            return
        async_stop_not_after = time.monotonic() + 1
        while Path(f"/proc/{original['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] != 'T':
            if time.monotonic() >= async_stop_not_after:
                raise TimeoutError('Original worker did not enter its requested stopped state')
            time.sleep(0.001)
        write(root, 'injected.json', {'at': time.monotonic(), 'worker': original, 'action': action,
                                      'observed_process_state': 'T', 'clock_basis': clock_basis})
        while not (root / 'release').exists():
            if poller.poll(0):
                raise RuntimeError('Original worker died while its startup was deliberately held')
            if time.monotonic() >= deadline:
                raise TimeoutError('Startup hold outlived the original campaign and containment allowance')
            if Path(f"/proc/{original['pid']}/stat").read_text().rsplit(')', 1)[1].split()[0] != 'T':
                raise RuntimeError('Original startup worker left its stopped state without release')
            last_stopped_at = time.monotonic()
            time.sleep(0.005)
    finally:
        try:
            if stopped:
                try:
                    signal.pidfd_send_signal(descriptor, signal.SIGCONT)
                    write(root, 'resumed.json', {'at': time.monotonic(), 'worker': original,
                                                'last_stopped_at': last_stopped_at})
                except ProcessLookupError:
                    write(root, 'resumed.json', {'at': time.monotonic(), 'worker': original,
                                               'original_already_dead': True})
        finally:
            os.close(descriptor)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--action', choices=('hold', 'kill'), required=True)
    parser.add_argument('--worker-json', type=json.loads, default=None)
    args = parser.parse_args()
    def stop(_number, _frame):
        raise InterruptedError('Startup observer received deliberate stopping')
    signal.signal(signal.SIGTERM, stop)
    try:
        inject(args.root, args.action, args.worker_json)
    except BaseException as cause:
        if args.root.is_dir():
            write(args.root, 'failed.json', {'at': time.monotonic(), 'error': str(cause),
                                            'exception_type': type(cause).__name__})
        raise
    finally:
        if args.root.is_dir():
            write(args.root, 'finished.json', {'at': time.monotonic()})


if __name__ == '__main__':
    main()
