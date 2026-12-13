"""Supply isolated local peers and captured inputs to the unchanged service."""

import argparse
from base64 import b64encode
import asyncio
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path('/fixture-state')
CONFIG = Path('/fixture-config')
INTERPRETER = Path('/fixture-interpreter')
IPC = Path('/fixture-ipc')
REFERENCE = Path('/workspace/benchmark/20261015T065506.188575Z-4331147244aa')


def write_json(path, value):
    temporary = path.with_name('.' + path.name + '.next')

    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    temporary.replace(path)


def scientific_profile(policy):
    return {
        'runner': asdict(policy.runner),
        'process': asdict(policy.process),
        'interpreter': policy.interpreter,
    }


def initialize():
    """Give the fixture owner private writable roots before read-only service start."""

    for directory in (ROOT, CONFIG, INTERPRETER, IPC):
        directory.chmod(0o700)
        os.chown(directory, 65532, 65532)


def scientific_document(wire):
    spectra = {
        '1H': {
            'peaks': [
                {
                    'shift_lo': peak['centroid'],
                    'shift_hi': peak['centroid'],
                    'integral': str(peak['nH']),
                    'multiplicity': peak['category'],
                    'j_hz': [
                        value
                        for value in peak['j_values'].split('_')
                        if value
                    ],
                }
                for peak in wire['h_nmr_peaks']
            ]
        }
    }

    if 'c_nmr_peaks' in wire:
        spectra['13C'] = {'peaks': [{'shift': peak['delta (ppm)']} for peak in wire['c_nmr_peaks']]}

    return {
        'schema_id': 'nmrpeak.structure_generation.request.v1',
        'model_input': {'formula': wire['molecular_formula'], 'spectra': spectra},
    }


def scientific_prose(document):
    model = document['model_input']
    lines = ['Molecular formula: ' + model['formula'] + '.']

    for peak in model['spectra']['1H']['peaks']:
        lines.append(
            f"Unassigned 1H peak: {peak['shift_lo']} ppm; integral {peak['integral']} H; "
            f"multiplicity {peak['multiplicity']}; J values (Hz): {json.dumps(peak['j_hz'])}."
        )

    for peak in model['spectra'].get('13C', {}).get('peaks', []):
        lines.append(f"Unassigned 13C peak: {peak['shift']} ppm.")

    return '\n'.join(lines)


async def serve(selection, provider_ref):
    import httpx
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    from provider_core.attempt_record import TerminalOperation
    from provider_core.delivery_store import DeliveryQueue, QueueLimits
    from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
    from provider_core.validation.upstream.nmr.v1.attempt_request import read_complete_body, read_fail_body
    from nmrpeak_provider.canonical_json import canonical_json_bytes
    from nmrpeak_provider.provider_config import decode_provider_config
    from tests.fakes.model_http import LoopbackHTTP, reply
    from tests.fakes.shared_api import SharedApi

    from nmrpeak_provider.lifecycle_lane import CHF_LIFECYCLE_LANE, HF_LIFECYCLE_LANE
    from nmrpeak_provider.product_result import CHF_RESULT_IDENTITY, HF_RESULT_IDENTITY
    from nmrpeak_provider.scientific_contract import CHF_SCIENTIFIC_CONTRACT_ID, HF_SCIENTIFIC_CONTRACT_ID

    lanes = {
        'hf': (HF_LIFECYCLE_LANE, HF_RESULT_IDENTITY, HF_SCIENTIFIC_CONTRACT_ID),
        'chf': (CHF_LIFECYCLE_LANE, CHF_RESULT_IDENTITY, CHF_SCIENTIFIC_CONTRACT_ID),
    }

    cases = {case['id']: case['inputs'] for case in json.loads((REFERENCE / 'cases.json').read_text())['cases']}
    references = {}

    for line in (REFERENCE / 'outputs.jsonl').read_text().splitlines():
        row = json.loads(line)

        if (row['phase'] == 'measured') and (row['device'] == 'baseline-cpu'):
            key = (row['lane'], row['case'])
            previous = references.setdefault(key, row['candidates'])

            if previous != row['candidates']:
                raise AssertionError('Pinned ordered reference calculations disagree')

    (inputs, expected, prose, sequences) = ({}, {}, {}, {})

    for name in ('hf', 'chf'):
        (lane, result_identity, contract_id) = lanes[name]
        sequences[name] = []

        for (index, (case, route)) in enumerate((('small', 'structured'), ('medium', 'structured'), ('small', 'prose'))):
            value = scientific_document(cases[case][name])
            source = scientific_prose(value)
            raw = source.encode() if route == 'prose' else canonical_json_bytes(value)
            job = f'job:{name}-{index}-{case}-{route}'
            inputs[job] = (lane.offering.analysis_kind_ref, raw)

            sequences[name].append(job)

            expected[job] = {
                'raw_candidates': references[(name, case)],
                'provenance': {
                    'runner_ref': result_identity.runner_ref,
                    'runner_contract_id': contract_id,
                    'checkpoint_sha256': selection[name]['checkpoint'],
                    'source_closure_sha256': selection[name]['source_closure'],
                    'image_input_id': selection[name]['input_id'],
                    'target': 'cpu-x86_64',
                    'device': 'cpu',
                    'decode_policy_id': selection[name]['decode_policy'],
                },
            }

            prose[source] = value

    api = SharedApi({})
    released = healthy_released = False
    delivered = {'hf': [], 'chf': []}

    write_json(
        ROOT / 'selected-inputs.json',
        {
            job: {'kind': kind, 'utf8': raw.decode()}
            for (job, (kind, raw)) in inputs.items()
        },
    )

    write_json(ROOT / 'expected-references.json', expected)
    api.provider_ref = provider_ref
    (calls, reports, start_times) = ([], {}, {})
    announcements = []
    active_fault = selection.get('active_fault')
    idle_fault = selection.get('idle_fault')
    fault = active_fault or idle_fault

    unavailable = (
        fault['family'] if (fault is not None) and ((fault['action'] == 'kill') or (active_fault is not None)) else None
    )

    required = {job for job in expected if (unavailable is None) or not job.startswith('job:' + unavailable + '-')}

    if active_fault is not None:
        required.add(sequences[active_fault['family']][0])

    healthy = ('chf' if fault['family'] == 'hf' else 'hf') if fault is not None else None
    delivery_family = selection.get('delivery_loss_family')
    lost_ack_job = sequences[delivery_family][0] if delivery_family is not None else None
    dropped_ack = None

    def api_reply(request, _index):
        nonlocal released, healthy_released

        if (not released) and (ROOT / 'release-jobs').exists():
            released = True

            families = (
                (active_fault['family'],)
                if (active_fault is not None) and (active_fault['action'] != 'cleanup')
                else sequences
            )

            if idle_fault is not None:
                families = (healthy,)

            api.inputs.update({sequences[name][0]: inputs[sequences[name][0]] for name in families})

        if (active_fault is not None) and (not healthy_released) and (ROOT / 'release-healthy').exists():
            healthy_released = True
            api.inputs[sequences[healthy][0]] = inputs[sequences[healthy][0]]

            write_json(ROOT / 'healthy-offered.json', {'at': asyncio.get_running_loop().time()})

        api_server.script.append(api_reply)

        wire = httpx.Request(
            request.method,
            api.origin + request.target,
            content=request.content,
            headers=request.headers
        )

        now = asyncio.get_running_loop().time()
        response = api.response(wire)

        if wire.url.path.endswith('/execution-attempts/start'):
            start_times.setdefault(json.loads(wire.content)['job_ref'], now)
            write_json(ROOT / 'started-attempts.json', api.started)

        if wire.url.path == '/provider/v1/hello':
            announcements.append(
                {
                    'at': now,
                    'kinds': [
                        entry['analysis_kind_ref']
                        for entry in json.loads(wire.content)['analysis_offerings']
                    ],
                }
            )

            write_json(ROOT / 'announcements.json', announcements)

        calls.append({'method': request.method, 'target': request.target, 'at': now})

        with (ROOT / 'api-calls.jsonl').open('a') as stream:
            stream.write(json.dumps(calls[-1]) + '\n')

        return reply(response, headers=(('cache-control', 'no-store'), ('nmr-api-topology', 'web')))

    def model_reply(request, _index):
        model_server.script.append(model_reply)
        body = json.loads(request.content)

        values = [
            prose[message['content']]
            for message in body['messages']
            if isinstance(message.get('content'), str) and (message['content'] in prose)
        ]

        if len(values) != 1:
            raise AssertionError('Model fixture requires exactly one original scientific source')

        return reply(
            {
                'choices': [
                    {
                        'finish_reason': 'tool_calls',
                        'message': {
                            'role': 'assistant',
                            'content': None,
                            'tool_calls': [
                                {
                                    'id': 'source-faithful-interpretation',
                                    'type': 'function',
                                    'function': {
                                        'name': 'submit_interpretation',
                                        'arguments': json.dumps({'value': values[0]}),
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        )

    api_server = await LoopbackHTTP([api_reply]).start()
    model_server = await LoopbackHTTP([model_reply]).start()
    api.origin = 'https://' + urlsplit(api_server.base_url).netloc
    grants = CONFIG / 'grants'

    grants.mkdir()
    key_source = '/run/config/nmrpeak-provider/grants/credential.json'
    ca_source = '/run/config/nmrpeak-provider/grants/api-ca.pem'
    signing_key = Ed25519PrivateKey.generate()

    key = {
        'schema_id': 'nmr.provider.private_signing_credential.v1',
        'profile': 'dev-local',
        'principal_ref': provider_ref,
        'credential_ref': 'credential:fixture',
        'algorithm': 'ed25519',
        'public_key_spki_der_b64': b64encode(
            signing_key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        ).decode('ascii'),
        'private_key_pkcs8_pem': signing_key
        .private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        .decode(
            'ascii'
        ),
    }

    credential_path = grants / 'credential.json'

    credential_path.write_bytes(canonical_json_bytes(key) + b'\n')
    credential_path.chmod(0o600)
    (grants / 'api-ca.pem').write_bytes(Path(api_server._certificates.name, 'ca.pem').read_bytes())
    endpoints = INTERPRETER

    (endpoints / 'model.key').write_text('local-fixture-key\n')
    (endpoints / 'model.key').chmod(0o600)
    (endpoints / 'ca.pem').write_bytes(Path(model_server._certificates.name, 'ca.pem').read_bytes())

    (endpoints / 'fixture.toml').write_text(
        f'url = "{model_server.base_url}/chat/completions"\n'
        f'model = "local-fixture"\n'
        f'key_file = "model.key"\n'
        f'ca_file = "ca.pem"\n'
    )

    provider_toml = f'''[logging]
level = "WARNING"

[logging.namespaces]
nmrpeak_provider = "INFO"
nmrpeak_runner = "INFO"

[diagnostics]
operator = ["public", "input", "operator"]
job = ["public", "input"]
model = ["public", "input"]

[api]
origin = "{api.origin}"
profile = "dev-local"
topology = "web"
provider_ref = "{provider_ref}"
credential_file = "{key_source}"
ca_file = "{ca_source}"
exchange_seconds = 10
retirement_seconds = 5

[shared]
project = "nmr-api-delivery"
gid = 1000

[service]
maximum_preparations = 1

[service.limits]
maximum_attempts = 2
maximum_control_bytes = 262144
maximum_pending_terminal_bytes = 262144
maximum_input_bytes = 65536

[process]
feed_seconds = 0.05
hello_seconds = 1
observation_seconds = 0.1
recovery_seconds = 30
retry_max_seconds = 30
settle_seconds = 10

[runner]
connect_seconds = 30
ready_seconds = 240
validate_seconds = 30
generate_seconds = 600
retire_seconds = 20
close_seconds = 5

[interpreter]
max_freeform_input_bytes = 16384

[interpreter.policy]
interpretation_budget_seconds = 30
reject_combined_messages_and_tools_over_bytes = 1048576
end_model_visit_after_turns = 12
end_model_visit_after_rejections = 3
total_http_attempts_per_turn = 2
connection_timeout_seconds = 10
retain_history_up_to_bytes = 1048576
retain_history_up_to_records = 48

[interpreter.transport]
retirement_seconds = 5
request_bytes = 1048576
response_bytes = 262144
error_response_bytes = 16384

[generations]
hf = "qualification-hf"
chf = "qualification-chf"
'''

    config_path = CONFIG / 'provider.toml'

    config_path.write_text(provider_toml)
    policy = decode_provider_config(provider_toml.encode())

    write_json(
        ROOT / 'scientific-profile.json',
        scientific_profile(policy),
    )

    def accepted(item):
        with (ROOT / 'handoffs.jsonl').open('a') as stream:
            stream.write(
                json.dumps(
                    {
                        'job_ref': item.job_ref,
                        'attempt_ref': item.execution_attempt_ref,
                        'operation': item.operation.value,
                        'exact_body_base64': b64encode(item.body).decode(),
                    }
                )
                + '\n'
            )

        if (active_fault is not None) and (item.job_ref == sequences[active_fault['family']][1]):
            if active_fault['action'] == 'hold':
                raise AssertionError('Lost observation of unconfirmed science must not publish a terminal outcome')

            if (
                (item.operation is not TerminalOperation.FAIL) or
                (
                    item.execution_attempt_ref != api.started[item.job_ref]
                )
            ):
                raise AssertionError('Active worker death must not manufacture a successful report or a new Attempt')

            (code, message, _diagnostic) = read_fail_body(item.body, execution_attempt_ref=item.execution_attempt_ref)
            expected_code = 'scientific_failed' if active_fault['action'] == 'cleanup' else 'worker_crashed'

            if code != expected_code:
                raise AssertionError('Actual scientific fault did not retain its confirmed failure classification')

            failure = {'job_ref': item.job_ref, 'attempt_ref': item.execution_attempt_ref, 'failure_code': code}

            if active_fault['action'] == 'cleanup':
                failure['failure_message'] = message

            write_json(ROOT / 'active-failure.json', failure)

            return

        if (item.job_ref not in required) or (item.operation is not TerminalOperation.COMPLETE):
            raise AssertionError('Actual service did not return the selected completed calculation')

        (_schema, content) = read_complete_body(item.body, execution_attempt_ref=item.execution_attempt_ref)

        if (item.api_origin != api.origin) or (item.provider_ref != provider_ref):
            raise AssertionError('Terminal handoff belongs to a different provider binding')

        if item.execution_attempt_ref != api.started[item.job_ref]:
            raise AssertionError('Terminal handoff changed the original Attempt or duplicated its report')

        if item.job_ref in reports:
            if (
                (item.job_ref != lost_ack_job) or
                (dropped_ack is None) or
                any(
                    (dropped_ack['receipt'][key] != value)
                    for (key, value) in item.acceptance().items()
                )
            ):
                raise AssertionError('Repeated handoff differs from the original lost-ACK outcome')

            return

        decoded = json.loads(content)
        selected = expected[item.job_ref]

        if (
            (set(decoded) != {'schema_id', 'candidates', 'provenance'}) or
            (decoded['schema_id'] != 'nmrpeak.structure_candidates.result.v1') or
            (_schema != decoded['schema_id']) or
            any(
                (set(row) != {'generated_smiles'})
                for row in decoded['candidates']
            )
        ):
            raise AssertionError('Public scientific result does not match its declared schema')

        if [candidate['generated_smiles'] for candidate in decoded['candidates']] != selected['raw_candidates']:
            raise AssertionError('Actual service ordered raw strings differ from the pinned calculation: ' + item.job_ref)

        if decoded['provenance'] != selected['provenance']:
            raise AssertionError('Complete numerical provenance differs from the selected scientific contract')

        family = 'hf' if item.job_ref.startswith('job:hf-') else 'chf'
        index = len(delivered[family])

        if item.job_ref != sequences[family][index]:
            raise AssertionError('Actual calculation history did not preserve the selected A-B-A sequence')

        delivered[family].append(item.job_ref)

        if (index + 1) < len(sequences[family]):
            next_job = sequences[family][index + 1]
            api.inputs[next_job] = inputs[next_job]

        now = asyncio.get_running_loop().time()
        elapsed = now - start_times[item.job_ref]

        if elapsed > 120:
            raise AssertionError('Warm small/medium route exceeded its preselected 120-second allowance')

        reports[item.job_ref] = {
            'attempt': item.execution_attempt_ref,
            'sha256': sha256(content).hexdigest(),
            'at': now,
            'started_at': start_times[item.job_ref],
            'start_to_local_acceptance_seconds': elapsed,
        }

        write_json(ROOT / 'reports.json', reports)

        if (healthy is not None) and (len(delivered[healthy]) == 3) and not (ROOT / 'healthy-passed.json').exists():
            write_json(
                ROOT / 'healthy-passed.json',
                {
                    'reports': {
                        job: reports[job]
                        for job in sequences[healthy]
                    },
                    'calls': calls,
                    'started': api.started,
                    'announcements': announcements,
                },
            )

        if len(reports) == len(required):
            if len(model_server.requests) != (1 if unavailable is not None else 2):
                raise AssertionError('Only the selected available prose routes may invoke the interpretation peer')

            write_json(
                ROOT / 'passed.json',
                {
                    'reports': reports,
                    'calls': calls,
                    'model_requests': len(model_server.requests),
                    'api_publication_claimed': False,
                    'queue_rows': queue.inventory(api.origin, provider_ref),
                },
            )

    (ROOT / 'queue').mkdir(mode=0o700)
    (IPC / 'proxy-status').mkdir(mode=0o700)
    queue = DeliveryQueue(ROOT / 'queue', limits=QueueLimits(8, 1048576, 8, 1048576))
    inbox_type = SharedDeliveryInbox

    if lost_ack_job is not None:

        class LostAcknowledgementInbox(SharedDeliveryInbox):
            async def _respond(self, connection, writer, status, response_payload):
                nonlocal dropped_ack

                if (status == 200) and (response_payload['job_ref'] == lost_ack_job):
                    if dropped_ack is None:
                        row = await self.storage(
                            self.queue.status,
                            api.origin,
                            provider_ref,
                            response_payload['execution_attempt_ref']
                        )

                        dropped_ack = {
                            'receipt': response_payload,
                            'queue_row': row,
                            'next_job_offered': sequences[delivery_family][1] in api.inputs,
                            'at': asyncio.get_running_loop().time(),
                        }

                        write_json(ROOT / 'ack-dropped.json', dropped_ack)
                        writer.close()

                        return

                    if response_payload != dropped_ack['receipt']:
                        self.on_failure(
                            AssertionError('Retry changed the original durable acceptance receipt'),
                            {'event': 'lost_ack_retry_changed'},
                        )

                        writer.close()

                        return

                    write_json(
                        ROOT / 'ack-retry-held.json',
                        {
                            'receipt': response_payload,
                            'at': asyncio.get_running_loop().time(),
                            'since_drop_seconds': asyncio.get_running_loop().time() - dropped_ack['at'],
                        },
                    )

                    async with asyncio.timeout(30):
                        while not (ROOT / 'release-ack').exists():
                            await asyncio.sleep(0.01)

                await super()._respond(connection, writer, status, response_payload)

        inbox_type = LostAcknowledgementInbox

    inbox = inbox_type(
        queue,
        SharedDeliverySocket(IPC / 'http.sock', None),
        request_seconds=5,
        on_accepted=accepted,
        on_failure=lambda cause, _context: write_json(ROOT / 'failed.json', {'error': str(cause)}),
    )

    await inbox.start()
    proxy_log = (ROOT / 'proxy.log').open('wb')

    proxy = subprocess.Popen(
        [
            sys.executable,
            '-m',
            'provider_core.provider_proxy',
            '--interface',
            'lo',
            '--mode',
            'mapped',
            '--authority',
            urlsplit(api.origin).netloc,
            '--authority',
            urlsplit(model_server.base_url).netloc,
            '--address',
            'localhost=127.0.0.1',
            '--socket',
            str(IPC / 'proxy.sock'),
            '--ready-file',
            str(IPC / 'proxy-ready'),
            '--status-directory',
            str(IPC / 'proxy-status'),
            '--log-level',
            'WARNING',
        ],
        stdout=proxy_log,
        stderr=proxy_log,
    )

    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()

    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, stopped.set)

    try:
        async with asyncio.timeout(10):
            while not (IPC / 'proxy-ready').exists():
                if proxy.poll() is not None:
                    raise RuntimeError('Fixture SDK proxy exited before readiness')

                await asyncio.sleep(0.05)

        write_json(
            ROOT / 'ready.json',
            {
                'provider_ref': provider_ref,
                'api_origin': api.origin,
                'jobs': list(inputs),
                'clock_basis': {
                    'time_namespace': os.readlink('/proc/self/ns/time'),
                    'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                    'offsets': Path('/proc/self/timens_offsets').read_text(),
                },
                'analysis_kinds': {
                    name: lane[0].offering.analysis_kind_ref
                    for (name, lane) in lanes.items()
                },
            },
        )

        await stopped.wait()
    finally:
        proxy.terminate()
        await asyncio.to_thread(proxy.wait, 10)
        proxy_log.close()
        await inbox.close()

        write_json(
            ROOT / 'inbox-closed.json',
            {
                'failed': inbox.failed.is_set(),
                'failure_type': type(inbox.failure).__name__ if inbox.failure is not None else None,
            },
        )

        queue.close()
        await api_server.close()
        await model_server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)

    parser.add_argument('mode', choices=('initialize', 'serve'))
    parser.add_argument('--provider-ref')
    args = parser.parse_args()

    if args.mode == 'initialize':
        initialize()
    else:
        if args.provider_ref is None:
            parser.error('--provider-ref is required for serve mode')

        asyncio.run(serve(json.loads(os.environ['SCIENTIFIC_TEST_SELECTION_JSON']), args.provider_ref))


if __name__ == '__main__':
    main()
