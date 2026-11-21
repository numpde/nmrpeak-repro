"""Stop the second real generation after SDK entry, before neural calculation."""

import json
import os
from pathlib import Path
import signal
import time


ROOT = Path('/tmp/nmrpeak-active-science')


def hold_second_generation(runtime_type):
    """Keep contribution lifecycle and operation declarations unchanged."""
    generate = runtime_type.generate
    calls = 0

    def calculate(self, prepared):
        nonlocal calls
        calls += 1
        if calls == 2:
            ROOT.mkdir(mode=0o700)
            temporary = ROOT / 'held.next'
            temporary.write_text(json.dumps({'pid': os.getpid(), 'generation': calls,
                'stage': 'scientific_generate_entered_before_neural_calculation',
                'at': time.monotonic()}) + '\n')
            temporary.replace(ROOT / 'held.json')
            os.kill(os.getpid(), signal.SIGSTOP)
        return generate(self, prepared)

    runtime_type.generate = calculate


def construct_hf(*, startup):
    from nmrpeak_provider.hf_science import construct_hf as construct
    from models.nmrpeak_hf_v1.runner.runtime import NmrpeakHfRuntime
    hold_second_generation(NmrpeakHfRuntime)
    return construct(startup=startup)


def construct_chf(*, startup):
    from nmrpeak_provider.chf_science import construct_chf as construct
    from models.nmrpeak_chf_v1.runner.runtime import NmrpeakChfRuntime
    hold_second_generation(NmrpeakChfRuntime)
    return construct(startup=startup)
