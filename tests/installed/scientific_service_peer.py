"""Supply isolated local peers and captured inputs to the unchanged service."""

import argparse
from base64 import b64encode
import asyncio
from dataclasses import asdict, replace
from datetime import UTC, datetime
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
FROZEN = Path('/fixture-frozen')
IPC = Path('/fixture-ipc')
REFERENCE = Path('/workspace/benchmark/20261015T065506.188575Z-4331147244aa')


def write_json(path, value):
    temporary = path.with_name('.' + path.name + '.next')
    temporary.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    temporary.replace(path)


def initialize(provider_ref):
    """Only this one-shot mode needs root, to create the real admission inputs."""
    identity = Path('/fixture-identity/provider.lock')
    identity.write_text(provider_ref + '\n')
    identity.chmod(0o444)
    journal = Path('/fixture-journal/journal'); journal.mkdir(mode=0o700)
    os.chown(journal, 65532, 65532)
    for directory in (ROOT, CONFIG, FROZEN, IPC, Path('/fixture-journal')):
        directory.chmod(0o700)
        os.chown(directory, 65532, 65532)


def scientific_document(wire):
    spectra = {'1H': {'peaks': [
        {'shift_lo': peak['centroid'], 'shift_hi': peak['centroid'],
         'integral': str(peak['nH']), 'multiplicity': peak['category'],
         'j_hz': [value for value in peak['j_values'].split('_') if value]}
        for peak in wire['h_nmr_peaks']]}}
    if 'c_nmr_peaks' in wire:
        spectra['13C'] = {'peaks': [{'shift': peak['delta (ppm)']} for peak in wire['c_nmr_peaks']]}
    return {'schema_id': 'nmrpeak.structure_generation.request.v1',
            'model_input': {'formula': wire['molecular_formula'], 'spectra': spectra}}


def scientific_prose(document):
    model = document['model_input']
    lines = ['Molecular formula: ' + model['formula'] + '.']
    for peak in model['spectra']['1H']['peaks']:
        lines.append(f"Unassigned 1H peak: {peak['shift_lo']} ppm; integral {peak['integral']} H; "
                     f"multiplicity {peak['multiplicity']}; J values (Hz): {json.dumps(peak['j_hz'])}.")
    for peak in model['spectra'].get('13C', {}).get('peaks', []):
        lines.append(f"Unassigned 13C peak: {peak['shift']} ppm.")
    return '\n'.join(lines)


def frozen_generation(selection, provider_ref):
    from nmrpeak_provider.frozen_generation import FrozenFile, frozen_generation_id, render_frozen_generation_manifest
    from nmrpeak_provider.generation_runtime import GenerationLane, GenerationRuntime
    from nmrpeak_provider.lifecycle_lane import HF_LIFECYCLE_LANE, CHF_LIFECYCLE_LANE
    from nmrpeak_provider.product_result import HF_RESULT_IDENTITY, CHF_RESULT_IDENTITY, ProviderResultFacts
    from nmrpeak_provider.run_generation import CreatedAtWindow, RunGenerationIdentity
    from nmrpeak_provider.scientific_contract import HF_SCIENTIFIC_CONTRACT_ID, CHF_SCIENTIFIC_CONTRACT_ID
    lanes = []
    for name, lane, identity, contract in (
        ('hf', HF_LIFECYCLE_LANE, HF_RESULT_IDENTITY, HF_SCIENTIFIC_CONTRACT_ID),
        ('chf', CHF_LIFECYCLE_LANE, CHF_RESULT_IDENTITY, CHF_SCIENTIFIC_CONTRACT_ID),
    ):
        generation = RunGenerationIdentity(provider_ref, lane.offering.analysis_kind_ref,
            'qualification-' + name, CreatedAtWindow(datetime(2026, 1, 1, tzinfo=UTC)))
        facts = ProviderResultFacts(identity, contract, selection[name]['checkpoint'], selection[name]['input_id'])
        lanes.append(GenerationLane(lane, generation, facts))
    runtime = GenerationRuntime('sha256:' + '0' * 64, *lanes)
    files = (FrozenFile('hello/hf.txt', b'Local HF scientific qualification.'),
             FrozenFile('hello/chf.txt', b'Local CHF scientific qualification.'),
             FrozenFile('deployment/topology.json', json.dumps({'schema_id': 'nmrpeak.deployment_topology.v1', 'qualification_selection': selection}, sort_keys=True).encode()))
    manifest = render_frozen_generation_manifest(runtime, files)
    (FROZEN / 'manifest.json').write_bytes(manifest)
    for selected in files:
        destination = FROZEN / selected.path
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(selected.content)
    return runtime, frozen_generation_id(manifest)


async def serve(selection, provider_ref):
    import httpx
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from provider_core.attempt_record import TerminalOperation
    from provider_core.delivery_store import DeliveryQueue, QueueLimits
    from provider_core.shared_delivery_ipc import SharedDeliveryInbox, SharedDeliverySocket
    from provider_core.validation.upstream.nmr.v1.attempt_request import read_complete_body, read_fail_body
    from nmrpeak_provider.canonical_json import canonical_json_bytes
    from nmrpeak_provider.provider_config import api_input_target, decode_provider_template, render_provider_runtime_config
    from tests.fakes.model_http import LoopbackHTTP, reply
    from tests.fakes.shared_api import SharedApi
    from tests.unit.test_provider_startup_inputs import credential_document
    from tests.unit.test_runtime_config_v2 import TEMPLATE

    runtime, frozen_id = frozen_generation(selection, provider_ref)
    cases = {case['id']: case['inputs'] for case in json.loads((REFERENCE / 'cases.json').read_text())['cases']}
    references = {}
    for line in (REFERENCE / 'outputs.jsonl').read_text().splitlines():
        row = json.loads(line)
        if row['phase'] == 'measured' and row['device'] == 'baseline-cpu':
            key = (row['lane'], row['case'])
            previous = references.setdefault(key, row['candidates'])
            if previous != row['candidates']:
                raise AssertionError('Pinned ordered reference calculations disagree')
    inputs, expected, prose, sequences = {}, {}, {}, {}
    for name, lane in zip(('hf', 'chf'), (runtime.hf, runtime.chf), strict=True):
        sequences[name] = []
        for index, (case, route) in enumerate((('small', 'structured'), ('medium', 'structured'), ('small', 'prose'))):
            value = scientific_document(cases[case][name])
            source = scientific_prose(value)
            raw = source.encode() if route == 'prose' else canonical_json_bytes(value)
            job = f'job:{name}-{index}-{case}-{route}'
            inputs[job] = (lane.lane.offering.analysis_kind_ref, raw)
            sequences[name].append(job)
            expected[job] = {'raw_candidates': references[(name, case)], 'provenance': {
                'runner_ref': lane.result_facts.identity.runner_ref,
                'runner_contract_id': lane.result_facts.runner_contract_id,
                'checkpoint_sha256': selection[name]['checkpoint'],
                'source_closure_sha256': selection[name]['source_closure'],
                'image_input_id': selection[name]['input_id'],
                'target': 'cpu-x86_64', 'device': 'cpu', 'decode_policy_id': selection[name]['decode_policy']}}
            prose[source] = value
    api = SharedApi({})
    released = healthy_released = False
    delivered = {'hf': [], 'chf': []}
    write_json(ROOT / 'selected-inputs.json', {job: {'kind': kind, 'utf8': raw.decode()}
                                              for job, (kind, raw) in inputs.items()})
    write_json(ROOT / 'expected-references.json', expected)
    api.provider_ref = provider_ref
    calls, reports, start_times = [], {}, {}
    announcements = []
    active_fault = selection.get('active_fault')
    idle_fault = selection.get('idle_fault')
    fault = selection.get('startup_fault') or active_fault or idle_fault
    unavailable = (fault['family'] if fault is not None and (fault['action'] == 'kill' or active_fault is not None) else None)
    required = {job for job in expected if unavailable is None or not job.startswith('job:' + unavailable + '-')}
    if active_fault is not None:
        required.add(sequences[active_fault['family']][0])
    healthy = ('chf' if fault['family'] == 'hf' else 'hf') if fault is not None else None
    delivery_family = selection.get('delivery_loss_family')
    lost_ack_job = sequences[delivery_family][0] if delivery_family is not None else None
    dropped_ack = None

    def api_reply(request, _index):
        nonlocal released, healthy_released
        if not released and (ROOT / 'release-jobs').exists():
            released = True
            families = ((active_fault['family'],) if active_fault is not None
                        and active_fault['action'] != 'cleanup' else sequences)
            if idle_fault is not None:
                families = (healthy,)
            api.inputs.update({sequences[name][0]: inputs[sequences[name][0]] for name in families})
        if active_fault is not None and not healthy_released and (ROOT / 'release-healthy').exists():
            healthy_released = True
            api.inputs[sequences[healthy][0]] = inputs[sequences[healthy][0]]
            write_json(ROOT / 'healthy-offered.json', {'at': asyncio.get_running_loop().time()})
        api_server.script.append(api_reply)
        wire = httpx.Request(request.method, api.origin + request.target, content=request.content, headers=request.headers)
        now = asyncio.get_running_loop().time()
        response = api.response(wire)
        if wire.url.path.endswith('/execution-attempts/start'):
            start_times.setdefault(json.loads(wire.content)['job_ref'], now)
            write_json(ROOT / 'started-attempts.json', api.started)
        if wire.url.path == '/provider/v1/hello':
            announcements.append({'at': now, 'kinds': [entry['analysis_kind_ref']
                                  for entry in json.loads(wire.content)['analysis_offerings']]})
            write_json(ROOT / 'announcements.json', announcements)
        calls.append({'method': request.method, 'target': request.target, 'at': now})
        with (ROOT / 'api-calls.jsonl').open('a') as stream:
            stream.write(json.dumps(calls[-1]) + '\n')
        return reply(response, headers=(('cache-control', 'no-store'),
                                       ('nmr-api-topology', 'web')))

    def model_reply(request, _index):
        model_server.script.append(model_reply)
        body = json.loads(request.content)
        values = [prose[message['content']] for message in body['messages']
                  if isinstance(message.get('content'), str) and message['content'] in prose]
        if len(values) != 1:
            raise AssertionError('Model fixture requires exactly one original scientific source')
        return reply({'choices': [{'finish_reason': 'tool_calls', 'message': {
            'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'source-faithful-interpretation',
            'type': 'function', 'function': {'name': 'submit_interpretation',
                                          'arguments': json.dumps({'value': values[0]})}}]}}]})

    api_server = await LoopbackHTTP([api_reply]).start()
    model_server = await LoopbackHTTP([model_reply]).start()
    api.origin = 'https://' + urlsplit(api_server.base_url).netloc
    grants = CONFIG / 'grants'; grants.mkdir()
    key_source, ca_source = '/fixture/provider-key.json', '/fixture/api-ca.pem'
    key = credential_document(Ed25519PrivateKey.generate()); key['principal_ref'] = provider_ref
    for name, raw in ((key_source, canonical_json_bytes(key) + b'\n'),
                      (ca_source, Path(api_server._certificates.name, 'ca.pem').read_bytes())):
        (grants / api_input_target(name).name).write_bytes(raw)
    endpoints = CONFIG / 'interpreter'; endpoints.mkdir()
    (endpoints / 'model.key').write_text('local-fixture-key\n')
    (endpoints / 'ca.pem').write_bytes(Path(model_server._certificates.name, 'ca.pem').read_bytes())
    (endpoints / 'fixture.toml').write_text(f'url = "{model_server.base_url}/chat/completions"\nmodel = "local-fixture"\nkey_file = "model.key"\nca_file = "ca.pem"\n')
    policy = decode_provider_template(TEMPLATE)
    policy = replace(policy, api=policy.api | {'origin': api.origin, 'provider_ref': provider_ref,
        'credential_file': key_source, 'ca_file': ca_source},
        process=replace(policy.process, feed_interval_seconds=0.05, hello_interval_seconds=1,
            shutdown_drain_seconds=30, forced_join_seconds=2,
            observation=replace(policy.process.observation, poll_interval_seconds=0.1, gap_seconds=30)),
        runner=replace(policy.runner, connect_seconds=30, ready_seconds=240),
        interpreter=replace(policy.interpreter, interpretation_timeout_seconds=30))
    (CONFIG / 'provider.toml').write_bytes(render_provider_runtime_config(policy,
        frozen_generation_id=frozen_id, api_proxy_socket='/fixture-ipc/proxy.sock',
        outbox_socket='/fixture-ipc/outbox.sock'))
    write_json(ROOT / 'scientific-profile.json', {'runner': asdict(policy.runner),
        'process': asdict(policy.process), 'interpreter': asdict(policy.interpreter)})

    def accepted(item):
        with (ROOT / 'handoffs.jsonl').open('a') as stream:
            stream.write(json.dumps({'job_ref': item.job_ref, 'attempt_ref': item.execution_attempt_ref,
                'operation': item.operation.value, 'exact_body_base64': b64encode(item.body).decode()}) + '\n')
        if active_fault is not None and item.job_ref == sequences[active_fault['family']][1]:
            if active_fault['action'] == 'hold':
                raise AssertionError('Lost observation of unconfirmed science must not publish a terminal outcome')
            if item.operation is not TerminalOperation.FAIL or item.execution_attempt_ref != api.started[item.job_ref]:
                raise AssertionError('Active worker death must not manufacture a successful report or a new Attempt')
            code, message = read_fail_body(item.body, execution_attempt_ref=item.execution_attempt_ref)
            expected_code = 'scientific_failed' if active_fault['action'] == 'cleanup' else 'worker_crashed'
            if code != expected_code:
                raise AssertionError('Actual scientific fault did not retain its confirmed failure classification')
            failure = {'job_ref': item.job_ref, 'attempt_ref': item.execution_attempt_ref, 'failure_code': code}
            if active_fault['action'] == 'cleanup':
                failure['failure_message'] = message
            write_json(ROOT / 'active-failure.json', failure)
            return
        if item.job_ref not in required or item.operation is not TerminalOperation.COMPLETE:
            raise AssertionError('Actual service did not return the selected completed calculation')
        _schema, content = read_complete_body(item.body, execution_attempt_ref=item.execution_attempt_ref)
        if item.api_origin != api.origin or item.provider_ref != provider_ref:
            raise AssertionError('Terminal handoff belongs to a different provider binding')
        if item.execution_attempt_ref != api.started[item.job_ref]:
            raise AssertionError('Terminal handoff changed the original Attempt or duplicated its report')
        if item.job_ref in reports:
            if (item.job_ref != lost_ack_job or dropped_ack is None
                    or any(dropped_ack['receipt'][key] != value for key, value in item.acceptance().items())):
                raise AssertionError('Repeated handoff differs from the original lost-ACK outcome')
            return
        decoded = json.loads(content)
        selected = expected[item.job_ref]
        if (set(decoded) != {'schema_id', 'candidates', 'provenance'}
                or decoded['schema_id'] != 'nmrpeak.structure_candidates.result.v1'
                or _schema != decoded['schema_id']
                or any(set(row) != {'generated_smiles'} for row in decoded['candidates'])):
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
        if index + 1 < len(sequences[family]):
            next_job = sequences[family][index + 1]
            api.inputs[next_job] = inputs[next_job]
        now = asyncio.get_running_loop().time()
        elapsed = now - start_times[item.job_ref]
        if elapsed > 120:
            raise AssertionError('Warm small/medium route exceeded its preselected 120-second allowance')
        reports[item.job_ref] = {'attempt': item.execution_attempt_ref, 'sha256': sha256(content).hexdigest(),
                                 'at': now, 'started_at': start_times[item.job_ref],
                                 'start_to_local_acceptance_seconds': elapsed}
        write_json(ROOT / 'reports.json', reports)
        if (healthy is not None and len(delivered[healthy]) == 3
                and not (ROOT / 'healthy-passed.json').exists()):
            write_json(ROOT / 'healthy-passed.json', {'reports': {job: reports[job] for job in sequences[healthy]},
                'calls': calls, 'started': api.started, 'announcements': announcements})
        if len(reports) == len(required):
            if len(model_server.requests) != (1 if unavailable is not None else 2):
                raise AssertionError('Only the selected available prose routes may invoke the interpretation peer')
            write_json(ROOT / 'passed.json', {'reports': reports, 'calls': calls,
                'model_requests': len(model_server.requests), 'api_publication_claimed': False,
                'queue_rows': queue.inventory(api.origin, provider_ref)})

    (ROOT / 'queue').mkdir(mode=0o700)
    (IPC / 'proxy-status').mkdir(mode=0o700)
    queue = DeliveryQueue(ROOT / 'queue', limits=QueueLimits(8, 1048576, 8, 1048576))
    inbox_type = SharedDeliveryInbox
    if lost_ack_job is not None:
        class LostAcknowledgementInbox(SharedDeliveryInbox):
            async def _respond(self, connection, writer, status, response_payload):
                nonlocal dropped_ack
                if status == 200 and response_payload['job_ref'] == lost_ack_job:
                    if dropped_ack is None:
                        row = await self.storage(self.queue.status, api.origin, provider_ref,
                                                 response_payload['execution_attempt_ref'])
                        dropped_ack = {'receipt': response_payload, 'queue_row': row,
                                       'next_job_offered': sequences[delivery_family][1] in api.inputs,
                                       'at': asyncio.get_running_loop().time()}
                        write_json(ROOT / 'ack-dropped.json', dropped_ack)
                        writer.close()
                        return
                    if response_payload != dropped_ack['receipt']:
                        self.on_failure(AssertionError('Retry changed the original durable acceptance receipt'),
                                        {'event': 'lost_ack_retry_changed'})
                        writer.close()
                        return
                    write_json(ROOT / 'ack-retry-held.json', {'receipt': response_payload,
                               'at': asyncio.get_running_loop().time(),
                               'since_drop_seconds': asyncio.get_running_loop().time() - dropped_ack['at']})
                    async with asyncio.timeout(30):
                        while not (ROOT / 'release-ack').exists():
                            await asyncio.sleep(0.01)
                await super()._respond(connection, writer, status, response_payload)
        inbox_type = LostAcknowledgementInbox
    inbox = inbox_type(queue, SharedDeliverySocket(IPC / 'outbox.sock', None), request_seconds=5,
                               on_accepted=accepted, on_failure=lambda cause, _context: write_json(ROOT / 'failed.json', {'error': str(cause)}))
    await inbox.start()
    proxy_log = (ROOT / 'proxy.log').open('wb')
    proxy = subprocess.Popen([sys.executable, '-m', 'provider_core.provider_proxy', '--interface', 'lo',
        '--mode', 'mapped', '--authority', urlsplit(api.origin).netloc, '--address', 'localhost=127.0.0.1',
        '--socket', str(IPC / 'proxy.sock'), '--ready-file', str(IPC / 'proxy-ready'),
        '--status-directory', str(IPC / 'proxy-status'), '--log-level', 'WARNING'], stdout=proxy_log, stderr=proxy_log)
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
        write_json(ROOT / 'ready.json', {'provider_ref': provider_ref, 'api_origin': api.origin,
            'frozen_id': frozen_id, 'jobs': list(inputs),
            'clock_basis': {'time_namespace': os.readlink('/proc/self/ns/time'),
                'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                'offsets': Path('/proc/self/timens_offsets').read_text()},
            'analysis_kinds': {name: lane.generation.analysis_kind_ref
                               for name, lane in zip(('hf', 'chf'), (runtime.hf, runtime.chf))}})
        await stopped.wait()
    finally:
        proxy.terminate()
        await asyncio.to_thread(proxy.wait, 10)
        proxy_log.close()
        await inbox.close()
        write_json(ROOT / 'inbox-closed.json', {'failed': inbox.failed.is_set(),
                   'failure_type': type(inbox.failure).__name__ if inbox.failure is not None else None})
        queue.close()
        await api_server.close()
        await model_server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('initialize', 'serve'))
    parser.add_argument('--provider-ref', required=True)
    args = parser.parse_args()
    if args.mode == 'initialize':
        initialize(args.provider_ref)
    else:
        asyncio.run(serve(json.loads(Path('/selection.json').read_text()), args.provider_ref))


if __name__ == '__main__':
    main()
