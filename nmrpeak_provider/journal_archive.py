"""Archive a stopped, held report after an authenticated read proves Attempt closure.

Closure does not prove delivery. The exact original obligation remains private
and durable before its active slot is retired; this command never publishes it.
"""
from base64 import b64encode
from hashlib import sha256

from .attempt_journal import TerminalPending
from .attempt_journal_store import AttemptJournalStore
from .canonical_json import canonical_json_bytes
from .journal_archive_record import archived_original, require_archive_reason



async def archive_closed(*, journal, api, runtime, owner, execution_attempt_ref,
                   expected_record_digest, reason):
    """Caller holds deployment and provider locks and validates API volume binding."""
    require_archive_reason(reason)
    if (type(owner) is not dict or set(owner) != {'origin', 'topology', 'authority_id', 'provider_ref'}
            or owner['origin'] != api.origin or owner['topology'] != api.expected_topology
            or owner['provider_ref'] != runtime.hf.generation.provider_ref):
        raise ValueError('Authenticated API or provider differs from retained journal ownership')
    selected = [record for record in journal.records()
                if getattr(record, 'execution_attempt_ref', None) == execution_attempt_ref]
    if len(selected) != 1:
        raise ValueError('Select exactly one current retained Attempt; inspect again')
    record, = selected
    journal.require_current(record)
    raw = journal.record_bytes(record)
    digest = 'sha256:' + sha256(raw).hexdigest()
    if (type(record) is not TerminalPending or record.terminal_hold_action is None
            or record.terminal_reconciling or digest != expected_record_digest):
        raise ValueError('Selection does not match a held record; inspect again')
    runtime.resolve(record)
    snapshot = await api.read_attempt(record.execution_attempt_ref, job_ref=record.job_ref)
    if snapshot.state not in ('succeeded', 'failed', 'expired'):
        raise ValueError('API read did not prove Attempt closure; retained work remains held')
    facts = {'execution_attempt_ref': snapshot.execution_attempt_ref, 'job_ref': snapshot.job_ref,
             'state': snapshot.state, 'job_state': snapshot.job_state}
    document = {'schema_id': 'nmrpeak.closed_attempt_archive.v1', 'record_digest': digest,
                'execution_attempt_ref': execution_attempt_ref, 'owner': owner,
                'original_record_base64': b64encode(raw).decode('ascii'), 'reason': reason,
                'snapshot': facts, 'delivery': 'unconfirmed'}

    def validate_existing(existing):
        archived_original(existing, expected_digest=digest)
        if any(existing[key] != value for key, value in document.items() if key not in {'reason', 'snapshot'}):
            raise ValueError('Existing archive differs; preserve both and investigate')

    path = journal.archive_record(record, raw, document, validate_existing)
    from .archive_document import validate_archive_document
    result = {'schema_id': 'nmrpeak.journal_archive_result.v1', 'archive_path': str(path),
              'record_digest': digest, 'execution_attempt_ref': execution_attempt_ref,
              'delivery': 'unconfirmed',
              'retained': 'Exact original work, identity, hold and evidence remain in the private archive.',
              'api_effect': f'The API read confirmed Attempt state {snapshot.state}. No API mutation occurred; closure does not prove report delivery.',
              'automatic': 'This held record will no longer be retried; the provider remains stopped.',
              'next_actor': 'provider_operator',
              'next_action': 'Inspect the journal and resolve every remaining legacy obligation before restarting the owning provider; restart does not resend archived reports.'}
    validate_archive_document(result)
    return result
