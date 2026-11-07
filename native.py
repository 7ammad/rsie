"""Project-scoped native RSIE hooks; enrollment never grants host trust."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import uuid

import host
import rsie_core as core

EVENTS = ('SessionStart', 'UserPromptSubmit', 'Stop')
# These identities describe this process's imported modules, not arbitrary files
# subsequently found at an application location. Local receipts are not attestation.
LOADED_MODULES = {str(Path(module.__file__).resolve()): hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
                  for module in (sys.modules[__name__], host, core)}


def verify_loaded_modules(turn):
    modules = turn.get('loaded_modules')
    if modules is None:
        return  # Method-only tasks have no executable artifact consumption claim.
    core.require(modules == LOADED_MODULES, 'Native loaded module identities changed since lifecycle start')
    for path, sha in modules.items():
        core.require(hashlib.sha256(core.filesystem_path(Path(path)).read_bytes()).hexdigest() == sha,
                     'Native loaded module differs from current disk: ' + path)


def record_native_use(manifest, config, turn, task_id, session_id):
    activation = core.run(manifest['config'], ['activation'])
    for name, artifact in activation.get('artifacts', {}).items():
        modules = {str((Path(artifact['manifest']['location']) / f['relative_path']).resolve()): f['sha256']
                   for f in artifact['manifest']['files']}
        if not all(LOADED_MODULES.get(path) == sha for path, sha in modules.items()):
            continue  # Unrelated artifacts require explicit operator consumption evidence.
        turn.setdefault('loaded_modules', dict(LOADED_MODULES))
        verify_loaded_modules(turn)
        directory = state_path(manifest, config).parent / task_id
        evidence = directory / ('loaded-' + name + '.json')
        value = dict(task_id=task_id, session_id=session_id, name=name, id=artifact['id'],
                     sha256=artifact['sha256'], modules=modules,
                     limitation='Local adapter-reported imported module identity; not authenticated process attestation')
        if core.filesystem_path(evidence).exists():
            core.require(read(evidence) == value, 'Native loaded module use evidence changed')
        else:
            write(evidence, value)
        spec = directory / ('use-' + name + '.json')
        write(spec, dict(name=name, id=artifact['id'], sha256=artifact['sha256'], evidence=str(evidence),
                         use_step='Native adapter imported these declared modules for this task/session'))
        core.run(manifest['config'], ['task-artifact-use', task_id, '--file', str(spec)],
                 native_adapter=dict(task_id=task_id, session_id=session_id, loaded_modules=dict(turn['loaded_modules'])))


def read(path):
    return json.loads(core.filesystem_path(path).read_text(encoding='utf-8-sig'))


def write(path, value):
    path = Path(path)
    filesystem_path = core.filesystem_path
    # Keep the normal stored path identity; extended syntax is local to IO.
    # The full exclusive UUID name may exceed MAX_PATH even when the target does not.
    Path(filesystem_path(path.parent)).mkdir(parents=True, exist_ok=True)
    if os.name == 'nt':
        temporary = str(path.parent / ('.native-' + uuid.uuid4().hex))
        fd = os.open(filesystem_path(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    else:
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.native-')
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as stream:
            json.dump(value, stream, ensure_ascii=True, indent=2)
        os.replace(filesystem_path(temporary), filesystem_path(path))
    finally:
        if os.path.exists(filesystem_path(temporary)):
            os.unlink(filesystem_path(temporary))


def owned_paths(project, host_id):
    core.require(host_id in ('codex', 'claude'), 'Unsupported native host')
    project = Path(project).resolve(strict=True)
    manifest = (project / '.rsie-native' / (host_id + '.json')).resolve()
    settings = (project / ('.codex/hooks.json' if host_id == 'codex' else '.claude/settings.local.json')).resolve()
    core.require(manifest.is_relative_to(project) and settings.is_relative_to(project), 'Native owned path escapes enrolled project')
    return manifest, settings


def enrollment(path):
    manifest = read(path)
    core.require(manifest.get('schema') == 'rsie-native-enrollment-v1', 'Invalid native enrollment')
    expected_manifest, expected_settings = owned_paths(manifest['project_root'], manifest['host'])
    core.require(Path(path).resolve() == expected_manifest and Path(manifest['manifest']).resolve() == expected_manifest, 'Enrollment manifest path changed')
    core.require(Path(manifest['settings']).resolve() == expected_settings, 'Enrollment settings path differs from expected host path')
    config = core.read_config(manifest['config'])
    core.require(config['agent_id'] == manifest['agent_id'], 'Enrollment agent identity changed')
    core.require(Path(path).resolve() == Path(manifest['manifest']), 'Enrollment path changed')
    core.require(Path(manifest['config']).resolve().parent == Path(manifest['workspace']), 'Enrollment workspace changed')
    core.require(all(Path(config[k]).is_relative_to(Path(manifest['workspace'])) for k in ('state_path', 'evidence_dir', 'methods_path')), 'Workspace storage escapes enrolled agent')
    contract = read(Path(manifest['workspace']) / 'host-contract.json')
    core.require(contract.get('host') == manifest['host'] and contract.get('agent_id') == manifest['agent_id'], 'Enrollment host identity changed')
    return manifest, config


def enroll(project, config_path, host_id, register_ref):
    core.require(host_id in ('codex', 'claude'), 'Unsupported native host')
    core.fields({'register_ref': register_ref}, 'register_ref')
    project = Path(project).resolve(strict=True)
    core.require(project.is_dir(), 'Project must be a directory')
    config_path = Path(config_path).resolve(strict=True)
    config = core.read_config(config_path)
    core.require(all(Path(config[k]).is_relative_to(config_path.parent) for k in ('state_path', 'evidence_dir', 'methods_path')), 'Workspace storage escapes enrolled agent')
    core.run(config_path, ['activation'])
    contract = read(config_path.parent / 'host-contract.json')
    core.require(contract['agent_id'] == config['agent_id'] and contract['host'] == host_id, 'Workspace host identity mismatch')
    manifest_path, settings = owned_paths(project, host_id)
    core.require(not core.filesystem_path(manifest_path).exists(), 'Project host already enrolled')
    value = read(settings) if core.filesystem_path(settings).exists() else {}
    core.require(isinstance(value, dict) and isinstance(value.get('hooks', {}), dict), 'Invalid existing hook settings')
    hooks = value.setdefault('hooks', {})
    owned = {}
    script = str(Path(__file__).resolve())
    args = [sys.executable, '-B', script, 'handle', '--manifest', str(manifest_path)]
    ps = '& ' + ' '.join("'" + x.replace("'", "''") + "'" for x in args)
    for event in EVENTS:
        core.require(isinstance(hooks.get(event, []), list), 'Existing event hooks must be a list')
        command = {'type': 'command', 'command': shlex.join(args), 'timeout': 30}
        if host_id == 'codex':
            command['commandWindows'] = ps
        else:
            command.update(command=ps, shell='powershell')
        entry = {'hooks': [command]}
        owned[event] = entry
        hooks.setdefault(event, []).append(entry)
    manifest = {'schema': 'rsie-native-enrollment-v1', 'enrollment_id': uuid.uuid4().hex,
        'manifest': str(manifest_path), 'project_root': str(project), 'config': str(config_path),
        'workspace': str(config_path.parent), 'agent_id': config['agent_id'], 'host': host_id,
        'register_ref': register_ref, 'settings': str(settings), 'owned_entries': owned,
        'settings_before_sha256': hashlib.sha256(core.filesystem_path(settings).read_bytes()).hexdigest() if core.filesystem_path(settings).exists() else None,
        'surface': 'unknown', 'surface_evidence': None, 'native_execution_verified': False}
    write(manifest_path, manifest)
    try:
        write(settings, value)
    except Exception:
        core.filesystem_path(manifest_path).unlink()
        raise
    return str(manifest_path)


def uninstall(path):
    manifest, _ = enrollment(path)
    settings = Path(manifest['settings'])
    value = read(settings) if core.filesystem_path(settings).exists() else {}
    core.require(isinstance(value, dict) and isinstance(value.get('hooks', {}), dict), 'Invalid existing hook settings')
    hooks = value.get('hooks', {})
    for event, owned in manifest['owned_entries'].items():
        entries = hooks.get(event, [])
        # Remove only the exact enrolled entry; edited entries belong to the user.
        if owned in entries:
            entries.remove(owned)
        if not entries:
            hooks.pop(event, None)
    if core.filesystem_path(settings).exists():
        write(settings, value)
    core.filesystem_path(Path(path)).unlink()
    return {'uninstalled': manifest['enrollment_id'], 'unrelated_settings_preserved': True}


def state_path(manifest, config):
    return Path(config['evidence_dir']) / 'native' / manifest['enrollment_id'] / 'lifecycle.json'


def status(path):
    manifest, config = enrollment(path)
    storage = state_path(manifest, config)
    return read(storage) if core.filesystem_path(storage).exists() else {'sessions': {}, 'events': []}


@contextmanager
def locked(manifest, config):
    lock = Path(config['base_dir']) / '.native-hook-lock'
    try:
        core.filesystem_path(lock).mkdir()
    except FileExistsError as error:
        raise core.WorkflowError('Native hook already active; unresolved reentry, no capture claimed') from error
    try:
        yield
    finally:
        core.filesystem_path(lock).rmdir()


def prepare(path, task_id, evidence_path):
    manifest, config = enrollment(path)
    packet = core.run(manifest['config'], ['task-show', task_id])
    task = packet['task']
    core.require(task['status'] == 'ready' and not task['started_signature'], 'Prepare before ordinary task execution')
    binding = task.get('measurement')
    core.require(binding and binding['host'] == manifest['host'] and task['register_ref'] == manifest['register_ref'], 'Prepared task identity mismatch')
    source = Path(evidence_path).resolve(strict=True)
    evidence = read(source)
    core.require(evidence.get('schema') == 'rsie-native-surface-v1', 'Invalid surface evidence schema')
    core.require(evidence.get('host') == manifest['host'] and evidence.get('task_id') == task_id, 'Surface evidence identity mismatch')
    core.fields(evidence, 'prompt_sha256 origin surface')
    core.require(evidence['surface'] == binding['surface'], 'Surface evidence differs from registered task')
    core.require(evidence['origin'] in ('operator-text-route', 'native-event'), 'Unsupported surface evidence origin')
    if evidence['origin'] == 'operator-text-route':
        core.require(evidence['surface'] == 'text' and evidence.get('input_route') == 'typed-text', 'Operator route cannot establish voice')
    else:
        event_receipt = evidence.get('native_event_receipt')
        core.require(isinstance(event_receipt, dict), 'Saved actual native payload receipt required')
        actual_path = Path(event_receipt['path']).resolve(strict=True)
        core.require(actual_path.is_relative_to(state_path(manifest, config).parent), 'Native payload must belong to enrollment')
        core.require(hashlib.sha256(core.filesystem_path(actual_path).read_bytes()).hexdigest() == event_receipt.get('sha256'), 'Native payload receipt changed')
        actual = read(actual_path)
        native_input = actual.get('input', {})
        core.require(actual.get('schema') == 'rsie-native-event-v1' and actual.get('host') == manifest['host']
                     and actual.get('agent_id') == manifest['agent_id'], 'Native payload identity mismatch')
        core.require(native_input.get('surface') == evidence['surface'] and native_input.get('task_id') == task_id,
                     'Actual native payload does not establish task modality; surface remains unknown')
        core.require(hashlib.sha256(native_input.get('prompt', '').encode('utf8')).hexdigest() == evidence['prompt_sha256'], 'Native payload prompt mismatch')
        core.require(any(r.get('receipt') == event_receipt for r in status(path)['events']), 'Native event not recorded by enrollment')
    with locked(manifest, config):
        state = status(path)
        core.require(not state.get('prepared'), 'A prepared task is already pending')
        state['prepared'] = {'task_id': task_id, 'surface_evidence': {'path': str(source), 'sha256': hashlib.sha256(core.filesystem_path(source).read_bytes()).hexdigest(), 'assessment': 'Per-run native surface attribution'}, 'evidence': evidence}
        write(state_path(manifest, config), state)
    return state['prepared']


def context(event, methods, turn=None):
    text = ('MANDATORY BEFORE FIRST FINAL RESPONSE: complete native result accounting before answering the user.\n'
            'Read the actual source/artifact; run task_read to record the read; run refresh; use its NEW result template '
            'and delivery_sha256; write actual observations to result_path; run finalize and verify ok:true; '
            'only then send the final response. Do not rely on Stop to remind you.\n'
            'Run provided commands independently, replacing ONLY angle-bracket data placeholders. '
            'Do not combine commands or add cd, variables, pipelines, exit-code expressions, or relative paths. '
            + ('No schema search is needed: the current result template is included below. ' if turn else
               'The task-specific commands and result template arrive with UserPromptSubmit. ')
            +
            'Never invent observations, zero counts, success or approval.\n')
    if turn:
        current = {k: turn.get(k) for k in ('task_id', 'turn_id', 'session_id', 'manifest', 'delivery_path', 'result_path', 'surface', 'surface_evidence')}
        text += '\nCurrent task/result paths: ' + json.dumps(current, ensure_ascii=True)
        delivery = read(turn['delivery_path'])
        engine = Path(__file__).resolve().parent
        interpreter = str(Path(sys.executable).resolve())
        native_cli = str(engine / 'native.py')
        core_cli = str(engine / 'cli.py')
        config_path = enrollment(turn['manifest'])[0]['config']
        commands = {
            'task_read': [interpreter, '-B', core_cli, '--config', config_path, 'task-read', turn['task_id'], '--path', '<ABS_SOURCE_PATH>', '--note', '<ACTUAL_READ_ASSESSMENT>'],
            'refresh': [interpreter, '-B', native_cli, 'refresh', '--manifest', turn['manifest'], '--session-id', turn['session_id']],
            'finalize': [interpreter, '-B', native_cli, 'finalize', '--manifest', turn['manifest'], '--session-id', turn['session_id']],
            'task_create': [interpreter, '-B', core_cli, '--config', config_path, 'task-create', '--file', '<PROSPECTIVE_TASK_JSON>'],
            'prepare': [interpreter, '-B', native_cli, 'prepare', '--manifest', turn['manifest'], '--task', '<REGISTERED_TASK_ID>', '--surface-evidence', '<ACTUAL_SURFACE_EVIDENCE_JSON>'],
            'host_schema_guide': str(engine / 'hosts' / 'README.md')}
        if delivery['host'] == 'claude':
            def bash_arg(value):
                value = value.replace('\\', '/')
                return "'" + value.replace("'", "'\"'\"'") + "'" if '/' in value or value.startswith('<') or ' ' in value else value
            bash_commands = {name: ' '.join(bash_arg(value) for value in commands[name])
                             for name in ('task_read', 'refresh', 'finalize')}
            text += ('\nUse the Bash tool for these exact absolute commands; preserve forward slashes and quoting. '
                     'Each entry is one separate tool call. Do not translate to PowerShell.\n'
                     'Claude Bash commands (one operation per tool call): ' + json.dumps(bash_commands, ensure_ascii=True))
        text += '\nResolved executable argv (replace only angle-bracket data placeholders): ' + json.dumps(commands, ensure_ascii=True)
        template = {k: delivery[k] for k in ('agent_id', 'host', 'surface', 'task_id', 'project')}
        template.update(delivery_sha256=delivery['receipt_sha256'], observation_id=turn['task_id'] + '-result',
            method_versions={k: {'id': v['id'], 'sha256': v['sha256']} for k, v in delivery['methods'].items()},
            phase='activation-check', method_step=None, visible_output=None, source_available=None,
            source_before_judgment=None, corrections=None, reminders=None, experience_disposition=None,
            task_success='unknown', signals=None)
        if delivery.get('measurement'):
            template.update({k: delivery['measurement'][k] for k in ('phase', 'protocol_id', 'protocol_sha256')})
            template.update(source_artifact=None, source_sha256=None)
            if delivery['measurement'].get('proposal'):
                template['proposal'] = delivery['measurement']['proposal']
        if delivery.get('artifacts'):
            template.update(artifact_versions={k: {'id': v['id'], 'sha256': v['sha256']}
                            for k, v in delivery['artifacts'].items()},
                            artifact_use=delivery['task'].get('artifact_use', {}))
        text += '\nCurrent result template (null fields REQUIRE actual observations; not valid until filled): ' + json.dumps(template, ensure_ascii=True)
        text += ('\nSignal object contract: every observed signal requires id, kind, diagnosis, observation, attribution. '
                 'id must be unique and match [A-Za-z0-9][A-Za-z0-9._-]{0,95} (1-96 characters). '
                 'kind is correction/failed-source-check/friction/success/opportunity; '
                 'diagnosis is missing-instruction/not-loaded/not-followed/unknown. '
                 'observation and attribution are nonempty strings describing actual evidence and its origin, not guesses. '
                 'For ordinary protocol work also include observation_id equal to this result observation_id, '
                 'source with the actual source-file path, and source_sha256 with its current SHA256. '
                 'Unqualified activation signals are linked to the result file by the host adapter. '
                 'Use signals:[] only when no signal was observed; never discard an observed correction or failed source check. '
                 'Each observed correction needs a kind:correction signal and corrections must equal their count. '
                 'source_before_judgment:failure needs a kind:failed-source-check signal. '
                 'Do not invent a success signal just to populate the list.')
        text += ('\nProspective count definitions: initial method delivery and planned task_read/refresh are exposure, '
                 'not corrective reminders merely because they occur. A message or native Stop continuation prompting '
                 'an omitted required step is a reminder. Actual human or validator corrections count as corrections, '
                 'including a rejected result that requires repair; record each observed correction with its source-linked '
                 'kind:correction signal. Record friction separately when observed; friction alone does not increment corrections. '
                 'No Stop repair does not establish zero corrections or reminders. Report only the observed task scope; '
                 'missing counts remain unresolved and capture is refused, never default them to zero. '
                 'An explicitly different frozen protocol definition takes precedence. These definitions apply prospectively; '
                 'do not reinterpret or rewrite historical raw observations.')
        text += ('\nRequired order before finishing: read actual source/artifact; run task_read argv to record that read; '
                 'run refresh argv; use its NEW template and delivery_sha256 (do not reuse the earlier receipt); '
                 'fill observed fields and source-linked signals; write JSON to result_path; run finalize argv and verify ok:true. '
                 'Finalize validates/captures/completes; repair refusal and run it again before answering. Do not assume another Stop will fire. '
                 'Null is missing, never invented zero/success. corrections/reminders must be observed integers; signals must be explicit list, '
                 'correction count must match correction signals and failed source checks require a failed-source-check signal. '
                 'experience_disposition is success/failure/opportunity/no-signal; source_before_judgment is success/failure/unknown. '
                 'method_step/visible_output must describe actual work, source_available must be observed boolean. '
                 'Stop remains a bounded enforcement fallback. Native-instructed finalize is recorded as agent-command, not a native Stop event. '
                 'Unknown observations remain unresolved. For eligible ordinary work, prospectively task-create with frozen measurement binding '
                 'then the resolved prepare argv above before submitting its prompt. '
                 'Automatic unqualified turns cannot be relabeled as ordinary measurements.')
    text += '\nRSIE exact current accepted methods (native hook delivery; surface attribution remains explicit):\n' + json.dumps(methods, ensure_ascii=True)
    return {'hookSpecificOutput': {'hookEventName': event, 'additionalContext': text}}


def capture_turn(manifest, config, state, turn, origin):
    verify_loaded_modules(turn)
    result_file = Path(turn['result_path'])
    observed = read(result_file)
    core.choice(observed, 'experience_disposition', ('success', 'failure', 'opportunity', 'no-signal'))
    core.require(isinstance(observed.get('signals'), list), 'Native result requires explicit signals list')
    core.require(all(isinstance(s, dict) for s in observed['signals']), 'Native signals must be objects')
    core.require(observed.get('corrections') == sum(s.get('kind') == 'correction' for s in observed['signals']), 'Corrections must equal linked signals')
    core.require(observed.get('source_before_judgment') != 'failure' or any(s.get('kind') == 'failed-source-check' for s in observed['signals']), 'Failed source check requires signal')
    if not turn.get('capture'):
        turn['capture'] = host.capture(manifest['config'], turn['delivery_path'], result_file)
        turn['capture_origin'] = origin
        write(state_path(manifest, config), state)
    core.run(manifest['config'], ['task-complete', turn['task_id'], '--note', 'Native instructed capture validated persisted result and experience'])
    turn.update(disposition='captured', result_receipt={'path': str(result_file), 'sha256': hashlib.sha256(core.filesystem_path(result_file).read_bytes()).hexdigest()})
    turn.pop('error', None)


def finalize(path, session_id):
    manifest, config = enrollment(path)
    with locked(manifest, config):
        state = status(path)
        turn = state['sessions'][session_id]['current']
        core.require(turn['disposition'] in ('pending', 'captured'), 'Unresolved/canceled native task cannot be finalized')
        operation = {'operation': 'finalize', 'origin': 'agent-command', 'task_id': turn['task_id'], 'session_id': session_id, 'at': core.stamp()}
        state.setdefault('operations', []).append(operation)
        try:
            if turn['disposition'] != 'captured':
                capture_turn(manifest, config, state, turn, 'agent-command')
            else:
                receipt = turn['result_receipt']
                core.require(hashlib.sha256(core.filesystem_path(Path(receipt['path'])).read_bytes()).hexdigest() == receipt['sha256'], 'Captured result changed')
            operation['disposition'] = 'captured'
            return {'task_id': turn['task_id'], 'disposition': 'captured', 'capture_origin': turn['capture_origin'], 'result_receipt': turn['result_receipt']}
        except (core.WorkflowError, OSError, ValueError, KeyError, TypeError) as error:
            operation['error'] = turn['error'] = str(error)
            raise
        finally:
            write(state_path(manifest, config), state)


def refresh(path, session_id):
    manifest, config = enrollment(path)
    with locked(manifest, config):
        state = status(path)
        turn = state['sessions'][session_id]['current']
        core.require(turn['disposition'] == 'pending' and not turn.get('capture'), 'Refresh only before capture of an active turn')
        directory = Path(turn['delivery_path']).parent
        delivery_path = directory / ('delivery-' + uuid.uuid4().hex + '.json')
        core.run(manifest['config'], ['task-brief', turn['task_id']])
        core.run(manifest['config'], ['task-start', turn['task_id']])
        record_native_use(manifest, config, turn, turn['task_id'], session_id)
        delivery = host.deliver(manifest['config'], manifest['host'], turn['task_id'], manifest['register_ref'], delivery_path, turn['surface'])
        turn['delivery_path'] = str(delivery_path)
        result = context('UserPromptSubmit', delivery['methods'], {k: v for k, v in turn.items() if k != 'context_output'})
        turn['context_output'] = result
        write(state_path(manifest, config), state)
        return result


def handle(path, payload):
    manifest, config = enrollment(path)
    core.require(isinstance(payload, dict), 'Hook input must be JSON object')
    core.fields(payload, 'hook_event_name session_id cwd')
    event = payload['hook_event_name']
    core.require(event in EVENTS, 'Unsupported hook event')
    cwd = Path(payload['cwd']).resolve(strict=True)
    core.require(cwd.is_relative_to(Path(manifest['project_root'])), 'Hook cwd is unenrolled')
    with locked(manifest, config):
        state = status(path)
        session = state['sessions'].setdefault(payload['session_id'], {'sequence': 0})
        turn = session.get('current')
        record = {'event': event, 'input': payload, 'at': core.stamp(), 'agent_id': manifest['agent_id'], 'host': manifest['host']}
        event_path = state_path(manifest, config).parent / ('event-' + uuid.uuid4().hex + '.json')
        write(event_path, {**record, 'schema': 'rsie-native-event-v1'})
        record['receipt'] = {'path': str(event_path), 'sha256': hashlib.sha256(core.filesystem_path(event_path).read_bytes()).hexdigest()}
        state['events'].append(record)
        storage = state_path(manifest, config)
        if event == 'SessionStart':
            if turn and turn['disposition'] == 'pending':
                verify_loaded_modules(turn)
            result = context(event, core.run(manifest['config'], ['activation'])['methods'])
        elif event == 'UserPromptSubmit':
            core.fields(payload, 'prompt')
            prompt_hash = hashlib.sha256(payload['prompt'].encode('utf8')).hexdigest()
            key = payload.get('turn_id')
            if turn and turn['prompt_sha256'] == prompt_hash and turn['disposition'] == 'pending' and (not key or turn.get('turn_id') == key):
                result = turn['context_output']
            else:
                core.require(not turn or turn['disposition'] != 'pending', 'Prior native turn remains unresolved; Stop must account for it')
                if turn:
                    session.setdefault('history', []).append(turn)
                prepared = state.get('prepared')
                surface = 'unknown'
                attribution = None
                if prepared:
                    surface_receipt = prepared['surface_evidence']
                    core.require(hashlib.sha256(core.filesystem_path(Path(surface_receipt['path'])).read_bytes()).hexdigest() == surface_receipt['sha256'], 'Surface evidence changed')
                    evidence = prepared['evidence']
                    core.require(evidence['prompt_sha256'] == prompt_hash, 'Prepared prompt differs from surface evidence')
                    core.require(not evidence.get('session_id') or evidence['session_id'] == payload['session_id'], 'Surface session mismatch')
                    core.require(not evidence.get('turn_id') or evidence['turn_id'] == key, 'Surface turn mismatch')
                    task_id = prepared['task_id']
                    surface, attribution = evidence['surface'], prepared['surface_evidence']
                else:
                    task_id = 'native-' + uuid.uuid4().hex
                    spec = {'id': task_id, 'owner': manifest['agent_id'], 'outcome': payload['prompt'], 'acceptance': 'Account for observed native turn',
                            'resume_action': 'Apply current methods', 'next_action': 'Execute authorized prompt', 'environment': 'native',
                            'route': manifest['host'], 'authority': 'enrolled native prompt', 'register_ref': manifest['register_ref'],
                            'constraints': ['No invented measurement or approval'], 'remaining': ['Persist actual result and experience']}
                    spec_path = Path(config['evidence_dir']) / (task_id + '.task.json')
                    write(spec_path, spec)
                    core.run(manifest['config'], ['task-create', '--file', str(spec_path)])
                core.run(manifest['config'], ['task-brief', task_id])
                core.run(manifest['config'], ['task-start', task_id])
                consumption = {}
                record_native_use(manifest, config, consumption, task_id, payload['session_id'])
                folder = storage.parent / task_id
                delivery_path = folder / 'delivery.json'
                delivery = host.deliver(manifest['config'], manifest['host'], task_id, manifest['register_ref'], delivery_path, surface)
                session['sequence'] += 1
                turn = {'task_id': task_id, 'turn_id': key, 'session_id': payload['session_id'], 'manifest': str(path),
                        'prompt_sha256': prompt_hash, 'delivery_path': str(delivery_path),
                        'result_path': str(folder / 'result.json'), 'surface': surface, 'surface_evidence': attribution,
                        'disposition': 'pending', 'metrics': None, 'stop_attempts': 0, 'prompt_event': record}
                turn.update(consumption)
                result = context(event, delivery['methods'], turn)
                turn['context_output'] = result
                session['current'] = turn
                state.pop('prepared', None)
        else:
            core.require(type(payload.get('stop_hook_active')) is bool, 'Stop reentry flag must be boolean')
            if not turn or turn['disposition'] != 'pending':
                result = {}
            else:
                core.require(not turn.get('turn_id') or payload.get('turn_id') == turn['turn_id'], 'Stop turn mismatch')
                try:
                    capture_turn(manifest, config, state, turn, 'native-stop')
                    result = {}
                except (core.WorkflowError, OSError, ValueError, KeyError, TypeError) as error:
                    turn['stop_attempts'] += 1
                    turn['error'] = str(error)
                    if payload['stop_hook_active'] or turn['stop_attempts'] >= 2:
                        core.run(manifest['config'], ['task-cancel', turn['task_id'], '--authority', 'native bounded Stop accounting', '--note', 'Unresolved native result: ' + str(error)])
                        turn.update(disposition='unresolved', metrics=None, unresolved_signals='unknown')
                        result = {}
                    else:
                        recovery = {'task_read': [sys.executable, '-B', str(Path(__file__).parent / 'cli.py'), '--config', manifest['config'],
                                    'task-read', turn['task_id'], '--path', '<ACTUAL_SOURCE_PATH>', '--note', '<ACTUAL_READ_ASSESSMENT>'],
                                    'refresh': [sys.executable, '-B', str(Path(__file__).resolve()), 'refresh', '--manifest', str(path), '--session-id', payload['session_id']],
                                    'finalize': [sys.executable, '-B', str(Path(__file__).resolve()), 'finalize', '--manifest', str(path), '--session-id', payload['session_id']]}
                        result = {'decision': 'block', 'reason': 'RSIE result/experience unresolved: ' + str(error) + '. Read source; run task_read then refresh argv; '
                                  'use its CURRENT result template to persist actual observations at ' + turn['result_path'] + '; run finalize argv and require ok:true before answering. '
                                  'Do not assume another Stop. No invented metrics. One continuation remains. Resolved recovery argv: ' + json.dumps(recovery, ensure_ascii=True)}
        record['output'] = result
        write(storage, state)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    e = sub.add_parser('enroll')
    e.add_argument('--project', required=True)
    e.add_argument('--config', required=True)
    e.add_argument('--host', choices=('codex', 'claude'), required=True)
    e.add_argument('--register-ref', required=True)
    u = sub.add_parser('uninstall')
    u.add_argument('--manifest', required=True)
    for name in ('handle', 'status', 'prepare', 'refresh', 'finalize'):
        command = sub.add_parser(name)
        command.add_argument('--manifest', required=True)
        if name == 'prepare':
            command.add_argument('--task', required=True)
            command.add_argument('--surface-evidence', required=True)
        if name in ('refresh', 'finalize'):
            command.add_argument('--session-id', required=True)
    args = parser.parse_args(argv)
    payload = None
    try:
        if args.command == 'handle':
            payload = json.load(sys.stdin)
            result = handle(args.manifest, payload)
        elif args.command == 'enroll':
            result = enroll(args.project, args.config, args.host, args.register_ref)
        elif args.command == 'uninstall':
            result = uninstall(args.manifest)
        elif args.command == 'prepare':
            result = prepare(args.manifest, args.task, args.surface_evidence)
        elif args.command == 'refresh':
            result = refresh(args.manifest, args.session_id)
        elif args.command == 'finalize':
            result = finalize(args.manifest, args.session_id)
        else:
            result = status(args.manifest)
        print(json.dumps(result if args.command == 'handle' else {'ok': True, 'result': result}, ensure_ascii=True))
        return 0
    except (core.WorkflowError, OSError, ValueError, KeyError, TypeError) as error:
        if args.command == 'handle' and isinstance(payload, dict) and payload.get('hook_event_name') == 'Stop':
            # Failed infrastructure cannot confer capture/measurement credit. Bound continuation.
            output = {} if payload.get('stop_hook_active') is True else {'decision': 'block', 'reason': 'RSIE native infrastructure failed; accounting remains unresolved: ' + str(error)}
            print(json.dumps(output, ensure_ascii=True))
            print(str(error), file=sys.stderr)
            return 0
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=True))
        return 1


if __name__ == '__main__':
    sys.exit(main())
