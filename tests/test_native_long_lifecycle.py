import importlib
import hashlib
import shutil
import json
import os
from pathlib import Path
import sys
import tempfile
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import onboard
import rsie_core as core


@unittest.skipUnless(os.name == 'nt', 'Observed Windows long-path lifecycle')
class LongNativeLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='rsie-lifecycle-'))
        self.addCleanup(lambda: shutil.rmtree('\\\\?\\' + str(self.root)))
        base = self.root / 'project'
        self.project = base / ('p' * (160 - len(str(base)) - 1))
        self.project.mkdir(parents=True)
        onboard.onboard(self.project / 'agents', 'fixture-agent', ROOT / 'examples/methods.json', 'codex')
        self.config = self.project / 'agents/fixture-agent/config.json'

    def test_long_root_prepare_read_refresh_finalize_capture(self):
        native = importlib.import_module('native')
        manifest = native.enroll(self.project, self.config, 'codex', 'fixture-project')
        def spec(name, value):
            path = self.config.parent / name
            path.write_text(json.dumps(value))
            return str(path)
        protocol = core.run(self.config, ['protocol-freeze', '--file', spec('protocol.json', {
            'id': 'fixture-protocol', 'version': 1, 'task_family': 'review', 'eligible_hosts': ['codex'],
            'eligible_surfaces': ['text'], 'metric_definitions': {k: 'observed fixture ' + k for k in
                ('source_compliance', 'corrections', 'reminders', 'task_success', 'wall_minutes', 'review_minutes', 'usage')},
            'budget': 'local fixture', 'authority': 'isolated fixture'})])
        task = {'id': 'ordinary-1', 'owner': 'fixture', 'outcome': 'Read source', 'acceptance': 'source checked',
            'resume_action': 'read', 'next_action': 'read', 'environment': 'native', 'route': 'codex',
            'authority': 'fixture', 'register_ref': 'fixture-project', 'constraints': ['read source'], 'remaining': ['capture'],
            'measurement': {'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256'], 'purpose': 'ordinary-work',
                'work_type': 'review', 'host': 'codex', 'surface': 'text', 'phase': 'baseline'}}
        core.run(self.config, ['task-create', '--file', spec('task.json', task)])
        prompt = 'Read fixture source'
        evidence = {'schema': 'rsie-native-surface-v1', 'host': 'codex', 'task_id': 'ordinary-1', 'surface': 'text',
            'origin': 'operator-text-route', 'input_route': 'typed-text', 'prompt_sha256': hashlib.sha256(prompt.encode()).hexdigest()}
        with self.assertRaisesRegex(core.WorkflowError, 'Saved actual native payload'):
            native.prepare(manifest, 'ordinary-1', spec('fake-native-surface.json', {**evidence, 'origin': 'native-event', 'native_event': {'surface': 'text'}}))
        native.prepare(manifest, 'ordinary-1', spec('surface.json', evidence))
        event = {'hook_event_name': 'UserPromptSubmit', 'session_id': 'session', 'cwd': str(self.project), 'prompt': prompt, 'turn_id': 'turn'}
        with self.assertRaisesRegex(core.WorkflowError, 'prompt differs'):
            native.handle(manifest, {**event, 'prompt': 'wrong prompt'})
        native.handle(manifest, event)
        injected = native.status(manifest)['sessions']['session']['current']['context_output']['hookSpecificOutput']['additionalContext']
        for resolved in (str(Path(sys.executable).resolve()), str(ROOT / 'native.py'), str(ROOT / 'cli.py'),
                         str(self.config.resolve()), str(ROOT / 'hosts/README.md')):
            self.assertIn(json.dumps(resolved)[1:-1], injected)
        self.assertIn('"finalize":', injected)
        source = self.project / ('s' * 70) / ('s' * 40) / 'source.txt'
        core.filesystem_path(source.parent).mkdir(parents=True)
        core.filesystem_path(source).write_text('fixture source checked')
        self.assertGreater(len(str(source)), 260)
        core.run(self.config, ['task-read', 'ordinary-1', '--path', str(source), '--note', 'actual source read'])
        native.refresh(manifest, 'session')
        turn = native.status(manifest)['sessions']['session']['current']
        self.assertGreater(len(turn['delivery_path']), 260)
        delivery = native.read(turn['delivery_path'])
        refreshed_context = turn['context_output']['hookSpecificOutput']['additionalContext']
        self.assertIn(delivery['receipt_sha256'], refreshed_context)
        self.assertIn('"corrections": null', refreshed_context)
        self.assertNotIn('"prompt_event":', refreshed_context)
        result = {'delivery_sha256': delivery['receipt_sha256'], 'agent_id': 'fixture-agent', 'host': 'codex', 'surface': 'text',
            'task_id': 'ordinary-1', 'project': 'fixture-project', 'observation_id': 'native-observed-1',
            'method_versions': {k: {'id': v['id'], 'sha256': v['sha256']} for k, v in delivery['methods'].items()},
            'phase': 'baseline', 'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256'],
            'source_artifact': str(source), 'source_sha256': hashlib.sha256(core.filesystem_path(source).read_bytes()).hexdigest(),
            'method_step': 'Read fixture source', 'visible_output': 'fixture source checked', 'source_available': True,
            'source_before_judgment': 'success', 'corrections': 0, 'reminders': 0, 'experience_disposition': 'no-signal',
            'signals': [], 'task_success': True}
        stop = {'hook_event_name': 'Stop', 'session_id': 'session', 'cwd': str(self.project), 'turn_id': 'turn', 'stop_hook_active': False}
        native.write(turn['result_path'], {**result, 'corrections': 1})
        refusal = native.handle(manifest, stop)
        self.assertEqual(refusal['decision'], 'block')
        self.assertIn('"finalize":', refusal['reason'])
        self.assertEqual(core.run(self.config, ['inspect']).get('observations', {}), {})
        native.write(turn['result_path'], result)
        native_events_before = len(native.status(manifest)['events'])
        self.assertEqual(native.finalize(manifest, 'session')['disposition'], 'captured')
        self.assertEqual(native.finalize(manifest, 'session')['disposition'], 'captured')
        self.assertEqual(len(native.status(manifest)['events']), native_events_before)
        self.assertEqual(native.status(manifest)['sessions']['session']['current']['capture_origin'], 'agent-command')
        self.assertEqual(native.handle(manifest, stop), {})
        self.assertEqual(core.run(self.config, ['task-show', 'ordinary-1'])['task']['status'], 'completed')
        observations = core.run(self.config, ['inspect'])['observations']
        self.assertEqual(len(observations), 1)
        self.assertTrue(observations['native-observed-1']['measurement_eligible'])
        self.assertEqual(native.status(manifest)['sessions']['session']['current']['disposition'], 'captured')
        self.assertEqual(native.status(manifest)['sessions']['session']['current']['result_receipt']['sha256'], hashlib.sha256(core.filesystem_path(turn['result_path']).read_bytes()).hexdigest())

