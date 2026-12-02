"""Run the real declarations with a checkpoint-free stack in an SDK child."""

from pathlib import Path
from hashlib import sha256
from importlib.metadata import distribution
import json
import os
import signal
import time

from provider_core.scientific import AssetAccess
from provider_core.contribution import CallBinding
from provider_core.contribution_errors import ScientificRejection
from provider_core.process_wire import (
    MAX_DIAGNOSTIC_CHARACTERS, MAX_FAILURE_NODES, MAX_TRACEBACK_FRAMES,
    MAX_TRACEBACK_LOCATION_CHARACTERS,
)

from nmrpeak_provider.chf_science import ChfContribution
from nmrpeak_provider.hf_science import HfContribution
from nmrpeak_provider.nmrpeak_science import GeneratedCandidates
from nmrpeak_provider.scientific_state import PreparedNmrpeakInput


# SDK resolves this module on the worker main thread before constructing science.
if ("NMRPEAK_FIXTURE_WITNESS" in os.environ
        and (Path(os.environ["NMRPEAK_FIXTURE_WITNESS"]) / "ignore_term").exists()):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


# Fault injection stays in the SDK worker. The real SDK records scientific
# success before this result-encoding boundary is deliberately held or failed.
if ("NMRPEAK_FIXTURE_WITNESS" in os.environ
        and any((Path(os.environ["NMRPEAK_FIXTURE_WITNESS"]) / name).exists()
                for name in ("block_encoding", "large_encoding_failure"))):
    _encode_result = CallBinding.encode_result

    def blocked_encoding(self, value):
        if type(value) is GeneratedCandidates:
            witness = Path(os.environ["NMRPEAK_FIXTURE_WITNESS"])
            if (witness / "large_encoding_failure").exists():
                raise maximal_remote_failure((witness / "large_encoding_failure").read_text())
            (witness / "encoding_entered").touch()
            deadline = time.monotonic() + 5
            while not (witness / "release_encoding").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("fixture result encoding barrier was not released")
                time.sleep(0.005)
        return _encode_result(self, value)

    CallBinding.encode_result = blocked_encoding


def maximal_remote_failure(sensitive_text=""):
    """Synthetic SDK-legal diagnostic metadata, not an observed model traceback."""
    name = "\U00010400" * MAX_TRACEBACK_LOCATION_CHARACTERS
    namespace = {}
    source = f"def {name}(depth, message):\n    if depth:\n        return {name}(depth - 1, message)\n    raise RuntimeError(message)\n"
    exec(compile(source, name, "exec"), namespace)
    errors = []
    for _ in range(MAX_FAILURE_NODES):
        try:
            namespace[name](MAX_TRACEBACK_FRAMES, sensitive_text + "\U00010400" * (MAX_DIAGNOSTIC_CHARACTERS - len(sensitive_text)))
        except RuntimeError as error:
            errors.append(error)
    return ExceptionGroup("Conservative scientific diagnostic envelope", errors)


def installed_sdk_receipt():
    installed = distribution("provider-core")
    return {
        "direct_url": json.loads(installed.read_text("direct_url.json")),
        "files": {str(path): sha256(installed.locate_file(path).read_bytes()).hexdigest()
                  for path in installed.files if str(path).startswith("provider_core/") and str(path).endswith(".py")},
    }


class Stack:
    def __init__(self, witness):
        self.witness = witness

    def close(self):
        with (self.witness / "closed").open("a") as stream:
            stream.write("closed\n")
        if (self.witness / "block_close").exists():
            (self.witness / "close_entered").touch()
            deadline = time.monotonic() + 5
            while not (self.witness / "release_close").exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError("fixture close barrier was not released")
                time.sleep(0.005)
        if (self.witness / "fail_close").exists():
            raise RuntimeError("fixture scientific close failed")
        (self.witness / "close_completed").touch()


class Runtime:
    def __init__(self, witness):
        self.witness = witness

    def prepare(self, model_input):
        with (self.witness / "prepared").open("a") as stream:
            stream.write("prepared\n")
        if (self.witness / "crash_prepare").exists():
            os._exit(17)
        rejection = self.witness / "reject_remaining"
        if rejection.exists() and int(rejection.read_text()) > 0:
            rejection.write_text(str(int(rejection.read_text()) - 1))
            raise ScientificRejection("token_limit_exceeded", "fixture token-limit rejection")
        self._wait_for_release("prepare")
        if (self.witness / "fail_prepare").exists():
            raise RuntimeError("fixture scientific preparation failed")
        return PreparedNmrpeakInput(1, object())

    def generate(self, candidate):
        with (self.witness / "generated").open("a") as stream:
            stream.write("generated\n")
        self._wait_for_release("generate")
        if (self.witness / "fail_generate").exists():
            raise RuntimeError("fixture scientific calculation failed")
        result = self.witness / "generated_result.json"
        if result.exists():
            return json.loads(result.read_text())
        if (self.witness / "invalid_result").exists():
            return ["\x00"]
        if (self.witness / "empty_result").exists():
            return ["", "CCO", ""]
        return ["CCO"]

    def _wait_for_release(self, phase):
        if not (self.witness / ("block_" + phase)).exists():
            return
        deadline = time.monotonic() + 5
        while not (self.witness / ("release_" + phase)).exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("fixture scientific barrier was not released")
            time.sleep(0.005)


def initialize_stack(self) -> None:
    from nmrpeak_provider import nmrpeak_science
    nmrpeak_science.read_startup_file = lambda path, **_bounds: b"sha256:" + b"5" * 64 + b"\n"
    witness = Path(os.environ["NMRPEAK_FIXTURE_WITNESS"])
    self.stack = Stack(witness)
    self.runtime = Runtime(witness)
    (witness / "sdk.json").write_text(json.dumps(installed_sdk_receipt(), sort_keys=True))
    with (witness / "loads").open("a") as stream:
        stream.write("loaded\n")
    if (witness / "block_initialization").exists():
        deadline = time.monotonic() + 5
        while not (witness / "release_initialization").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("fixture initialization barrier was not released")
            time.sleep(0.005)
    if (witness / "fail_initialization").exists():
        raise RuntimeError("fixture partial initialization failed")
    if (witness / "fail_initialization_group").exists():
        raise ExceptionGroup("fixture grouped initialization failure", [ValueError("fixture model asset fault")])


class CheckpointFreeHf(HfContribution):
    def initialize(self, *, assets: AssetAccess) -> None:
        initialize_stack(self)


class CheckpointFreeChf(ChfContribution):
    def initialize(self, *, assets: AssetAccess) -> None:
        initialize_stack(self)


def construct_hf(*, startup):
    return CheckpointFreeHf(checkpoint_ref="sha256:" + "4" * 64)


def construct_chf(*, startup):
    return CheckpointFreeChf(checkpoint_ref="sha256:" + "4" * 64)
