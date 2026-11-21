"""Hold real scientific close after a controlled generation failure."""

import json
import os
from pathlib import Path
import time

from nmrpeak_provider.nmrpeak_science import NmrpeakContribution


ROOT = Path('/run/nmrpeak/qualification-close')
PRIVATE_DIAGNOSTIC = 'NMRPeak-private-scientific-diagnostic-canary'
_close = NmrpeakContribution.close


def held_close(self) -> None:
    ROOT.mkdir(mode=0o700)
    (ROOT / 'held.json').write_text(json.dumps({'pid': os.getpid(),
        'stage': 'scientific_close_entered', 'at': time.monotonic(),
        'clock_basis': {'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                        'offsets': Path('/proc/self/timens_offsets').read_text()}}) + '\n')
    deadline = time.monotonic() + 30
    while not (ROOT / 'release').exists():
        if time.monotonic() >= deadline:
            raise TimeoutError('Qualification did not release the original scientific close')
        time.sleep(0.005)
    _close(self)
    (ROOT / 'closed.json').write_text(json.dumps({'pid': os.getpid(), 'at': time.monotonic()}) + '\n')


# Constructor lookup imports this module before the SDK binds class lifecycle.
NmrpeakContribution.close = held_close


def fail_second_generation(runtime_type):
    generate = runtime_type.generate
    calls = 0

    def calculate(self, prepared):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError(PRIVATE_DIAGNOSTIC)
        return generate(self, prepared)

    runtime_type.generate = calculate


def construct_hf(*, startup):
    from nmrpeak_provider.hf_science import construct_hf as construct
    from models.nmrpeak_hf_v1.runner.runtime import NmrpeakHfRuntime
    fail_second_generation(NmrpeakHfRuntime)
    return construct(startup=startup)


def construct_chf(*, startup):
    from nmrpeak_provider.chf_science import construct_chf as construct
    from models.nmrpeak_chf_v1.runner.runtime import NmrpeakChfRuntime
    fail_second_generation(NmrpeakChfRuntime)
    return construct(startup=startup)
