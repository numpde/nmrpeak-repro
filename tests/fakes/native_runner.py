"""An SDK-owned child using the production HF/CHF science codecs, without weights."""

import argparse
from dataclasses import replace
import os
import signal
from pathlib import Path
import socket
import time
import weakref

from families.nmrpeak.runner_worker import serve_loaded_nmrpeak_runtime
from families.nmrpeak.runner_runtime import PreparedNmrpeakInput
from nmrpeak_provider.hf_binding import HfRunnerInput
from nmrpeak_provider.hf_runner_protocol import HF_RUNNER_CODEC, HF_RUNNER_CONTRACT_ID
from nmrpeak_provider.chf_runner_protocol import CHF_RUNNER_CODEC
from nmrpeak_provider.product_result import HF_RESULT_IDENTITY
from tests.unit.test_runner_session import FACTS, MODEL_INPUT, ready_frame
from nmrpeak_provider.runner_protocol import ValidatedFrame


def lane_contract(lane):
    facts, codec, model_input = FACTS, CHF_RUNNER_CODEC, MODEL_INPUT
    if lane == "hf":
        facts = replace(FACTS, identity=HF_RESULT_IDENTITY, runner_contract_id=HF_RUNNER_CONTRACT_ID)
        codec = HF_RUNNER_CODEC
        model_input = HfRunnerInput(MODEL_INPUT.molecular_formula, MODEL_INPUT.proton_peaks)
    ready = replace(
        ready_frame(), runner_ref=facts.identity.runner_ref,
        runner_contract_id=facts.runner_contract_id,
        decode_policy_id=facts.identity.decode_policy.decode_policy_id,
    )
    return facts, codec, ready, model_input


class EncodedInput:
    def __init__(self, model_input):
        self.model_input = model_input


class Runtime:
    def __init__(self, mode, connection, witness):
        self.mode, self.connection, self.witness = mode, connection, witness
        self.prepared = None

    def prepare(self, model_input):
        if self.mode == "validation_crash":
            os._exit(17)
        encoded = EncodedInput(model_input)
        self.prepared = weakref.ref(encoded)
        return PreparedNmrpeakInput(1, encoded)

    def generate(self, prepared):
        (self.witness / "generated").touch()
        if self.mode == "crash":
            os._exit(17)
        if self.mode == "reported_failure":
            raise RuntimeError("Scientific fixture failed")
        if self.mode == "eof_alive":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            time.sleep(60)
        return ["CCO"]


class WitnessConnection:
    def __init__(self, connection, codec, runtime):
        self.connection, self.codec, self.runtime = connection, codec, runtime

    def recv_into(self, destination):
        return self.connection.recv_into(destination)

    def sendall(self, data):
        if type(self.codec.decode_frame(data)) is ValidatedFrame:
            assert self.runtime.prepared() is not None
            (self.runtime.witness / "prepared").touch()
        self.connection.sendall(data)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lane", choices=("hf", "chf"), required=True)
    parser.add_argument("--session-fd", type=int, required=True)
    parser.add_argument("--lease-fd", type=int, required=True)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--witness-directory", type=Path, required=True)
    parser.add_argument("--generation-mode", choices=("healthy", "crash", "validation_crash", "reported_failure", "eof_alive"), default="healthy")
    options = parser.parse_args()
    _, codec, ready, _ = lane_contract(options.lane)
    Path("child.pid").write_text(str(os.getpid()))
    with socket.socket(fileno=options.session_fd) as connection:
        runtime = Runtime(options.generation_mode, connection, options.witness_directory)
        return serve_loaded_nmrpeak_runtime(
            WitnessConnection(connection, codec, runtime), runtime,
            replace(ready, boot_generation="boot:" + options.operation), codec,
        )


if __name__ == "__main__":
    raise SystemExit(main())
