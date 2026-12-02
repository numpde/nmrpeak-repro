"""Read installed SDK members and provider runtime source without loading models."""

from hashlib import sha256
from importlib import import_module, metadata
import json
from pathlib import Path
import sys

import provider_core
import nmrpeak_provider
role = sys.argv[1]
import_module('nmrpeak_provider.provider_main' if role == 'parent' else f'nmrpeak_provider.{role}_science')
if role == 'parent':
    from provider_core.execution import ConditionRecovery, ObservationRecovery
    from provider_core.interpreter_settings import InterpreterSettings
    from provider_core.job_service import JobServicePolicy
    from provider_core.ownership import LiveAttemptLimits

    if not all(callable(getattr(InterpreterSettings, name, None)) for name in ('from_config', 'new_interpreter')):
        raise AssertionError('Installed SDK lacks Peak shared-interpreter settings API')
    if not all(callable(value) for value in (JobServicePolicy, LiveAttemptLimits,
                                              ObservationRecovery, ConditionRecovery)):
        raise AssertionError('Installed SDK lacks the composed service policy API')
if 'torch' in sys.modules:
    raise AssertionError('Installed service metadata eagerly loaded the model stack')
distribution = metadata.distribution('provider-core')
if Path(provider_core.__file__) != distribution.locate_file('provider_core/__init__.py'):
    raise AssertionError('Imported SDK does not belong to the installed distribution')
sdk_root = Path(provider_core.__file__).parent
sdk = {}
for path in sdk_root.rglob('*'):
    if '__pycache__' not in path.parts and path.is_file():
        if path.is_symlink():
            raise AssertionError('Installed SDK contains an unexpected symbolic link')
        sdk['provider_core/' + str(path.relative_to(sdk_root))] = sha256(path.read_bytes()).hexdigest()
roots = {'nmrpeak_provider': Path(nmrpeak_provider.__file__).parent}
for name in ('families/nmrpeak', 'models/nmrpeak_hf_v1/runner', 'models/nmrpeak_chf_v1/runner'):
    root = Path('/opt/nmrpeak') / name
    if root.is_dir():
        roots[name] = root
sources = {name + '/' + str(path.relative_to(root)): sha256(path.read_bytes()).hexdigest()
           for name, root in roots.items() for path in root.rglob('*')
           if path.is_file() and path.suffix in ('.py', '.toml', '.md')}
print(json.dumps({'sdk_members': sdk, 'provider_runtime_sources': sources,
                  'sdk_archive': json.loads(distribution.read_text('direct_url.json')),
                  'model_stack_imported': False, 'shared_interpreter_api': role == 'parent',
                  'job_service_policy_api': role == 'parent'}, sort_keys=True))
