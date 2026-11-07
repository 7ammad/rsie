"""Public protocol and integrated ordinary-work capture contracts."""
import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import host
import rsie_core


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'config.json'
        self.write('methods.json', json.loads((ROOT / 'examples/methods.json').read_text()))
        self.write('config.json', {'agent_id': 'protocol-test', 'state_path': 'state.json',
                                  'evidence_dir': 'evidence', 'methods_path': 'methods.json'})
        self.run_core('init')

    def write(self, name, body):
        path = self.root / name
        path.write_text(json.dumps(body), encoding='utf8')
        return path

    def run_core(self, *args):
        return rsie_core.run(self.config, list(args))

    def freeze(self):
        spec = {'id': 'bridge-v1', 'version': 1, 'task_family': 'source-review',
                'eligible_hosts': ['codex'], 'eligible_surfaces': ['text'],
                'metric_definitions': {'source_compliance': 'success / available source tasks',
                    'corrections': 'linked correction count / tasks', 'reminders': 'observed count / tasks',
                    'task_success': 'reported success / tasks', 'wall_minutes': 'observed or unknown',
                    'review_minutes': 'observed or unknown', 'usage': 'observed or unknown'},
                'budget': 'Same local tools and time budget for every comparison case', 'authority': 'test fixture'}
        return self.run_core('protocol-freeze', '--file', str(self.write('protocol.json', spec)))

    def task_spec(self, protocol=None, **changes):
        spec = {'id': 'ordinary-1', 'owner': 'operator', 'outcome': 'review source',
                'acceptance': 'source reviewed', 'resume_action': 'return result', 'next_action': 'review',
                'environment': 'local', 'route': 'manual', 'authority': 'test fixture',
                'register_ref': 'project', 'constraints': ['preserve source'], 'remaining': ['capture']}
        if protocol:
            spec['measurement'] = {'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256'],
                'purpose': 'ordinary-work', 'work_type': 'source-review', 'host': 'codex',
                'surface': 'text', 'phase': 'baseline'}
        spec.update(changes)
        return spec

    def create(self, spec):
        return self.run_core('task-create', '--file', str(self.write('task.json', spec)))

    def test_protocol_freezes_prospectively_and_cannot_be_overwritten(self):
        missing = self.task_spec()
        missing['measurement'] = {'protocol_id': 'missing'}
        with self.assertRaises(rsie_core.WorkflowError):
            self.create(missing)
        protocol = self.freeze()
        self.assertEqual(protocol['version'], 1)
        self.assertEqual(protocol['stop_rules']['baseline_tasks'], 3)
        self.assertEqual(protocol['stop_rules']['post_adoption_tasks'], 5)
        self.assertEqual(protocol['stop_rules']['window_days'], 14)
        self.assertEqual(protocol['methods']['working']['id'], 'working-v1')
        self.assertEqual(self.run_core('protocol-read', protocol['id']), protocol)
        before = self.run_core('inspect')
        with self.assertRaises(rsie_core.WorkflowError):
            self.freeze()
        self.assertEqual(self.run_core('inspect'), before)
        self.create(self.task_spec(protocol))
        with self.assertRaises(rsie_core.WorkflowError):
            self.run_core('task-revise', 'ordinary-1', '--file', str(self.write('change.json', {
                'authority': 'test fixture', 'note': 'relabel', 'measurement': {}})))

    def ordinary(self):
        protocol = self.freeze()
        self.create(self.task_spec(protocol))
        self.run_core('task-brief', 'ordinary-1')
        self.run_core('task-start', 'ordinary-1')
        receipt = host.deliver(self.config, 'codex', 'ordinary-1', 'project', 'evidence/delivery.json')
        artifact = self.root / 'source.txt'
        artifact.write_text('actual source checked', encoding='utf8')
        result = {'delivery_sha256': receipt['receipt_sha256'], 'agent_id': 'protocol-test',
            'host': 'codex', 'surface': 'text', 'task_id': 'ordinary-1', 'project': 'project',
            'observation_id': 'ordinary-observation', 'method_versions': {
                k: {'id': v['id'], 'sha256': v['sha256']} for k, v in receipt['methods'].items()},
            'phase': 'baseline', 'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256'],
            'source_artifact': str(artifact), 'source_sha256': hashlib.sha256(artifact.read_bytes()).hexdigest(),
            'method_step': 'read source before judgment', 'visible_output': 'source reviewed',
            'source_before_judgment': 'success', 'source_available': True, 'corrections': 0, 'reminders': 0,
            'experience_disposition': 'success', 'task_success': True, 'signals': []}
        return protocol, receipt, result

    def capture(self, result):
        return host.capture(self.config, 'evidence/delivery.json', self.write('result.json', result))

    def assert_refused_atomically(self, result, pattern=None):
        before = self.run_core('inspect')
        with self.assertRaises(rsie_core.WorkflowError) as caught:
            self.capture(result)
        if pattern:
            self.assertIn(pattern, str(caught.exception))
        self.assertEqual(self.run_core('inspect'), before)

    def test_registered_task_requires_atomic_capture_before_close(self):
        protocol, receipt, result = self.ordinary()
        self.assertEqual(receipt['protocol']['sha256'], protocol['sha256'])
        with self.assertRaisesRegex(rsie_core.WorkflowError, 'experience'):
            self.run_core('task-complete', 'ordinary-1', '--note', 'source reviewed')
        self.assert_refused_atomically({**result, 'corrections': 1}, 'correction')
        self.assert_refused_atomically({**result, 'source_before_judgment': 'failure'}, 'failed-source')
        self.assert_refused_atomically({**result, 'phase': 'post-adoption'}, 'phase')
        self.assert_refused_atomically({**result, 'protocol_sha256': '0' * 64}, 'protocol')
        self.assert_refused_atomically({**result, 'method_versions': {}}, 'method')
        self.assert_refused_atomically({k: v for k, v in result.items() if k != 'source_artifact'})
        captured = self.capture(result)
        self.assertTrue(captured['measurement_eligible'])
        self.assertEqual(captured['observation']['protocol_sha256'], protocol['sha256'])
        self.assertEqual(captured['observation']['qualification'], 'integrated-protocol-v1')
        self.assert_refused_atomically(result)
        self.assertEqual(self.run_core('task-complete', 'ordinary-1', '--note', 'source reviewed')['completed'], 'ordinary-1')

    def test_correction_and_failed_source_signals_must_link_exact_sources(self):
        _, _, result = self.ordinary()
        signal = {'id': 'correction-1', 'kind': 'correction', 'diagnosis': 'not-followed',
                  'observation': 'operator corrected unsupported claim', 'observation_id': 'ordinary-observation',
                  'attribution': 'operator', 'source': result['source_artifact'], 'source_sha256': result['source_sha256']}
        failure = {**signal, 'id': 'failure-1', 'kind': 'failed-source-check',
                   'observation': 'source judgment check failed'}
        result.update(corrections=1, source_before_judgment='failure', experience_disposition='failure',
                      task_success=False, signals=[signal, failure])
        self.assert_refused_atomically({**result, 'signals': [signal]})
        self.assert_refused_atomically({**result, 'signals': [{**signal, 'observation_id': 'wrong'}, failure]})
        self.assert_refused_atomically({**result, 'signals': [{**signal, 'source_sha256': '0' * 64}, failure]})
        captured = self.capture(result)
        self.assertEqual(len(captured['signals']), 2)
        self.assertEqual(captured['signals'][0]['observation_id'], 'ordinary-observation')

    def test_registration_rejects_wrong_host_surface_family_and_legacy_relabel(self):
        protocol = self.freeze()
        spec = self.task_spec(protocol)
        for key, value in [('host', 'other'), ('surface', 'voice'), ('purpose', 'activation-check'),
                           ('work_type', 'build-fixture'), ('phase', 'activation-check')]:
            changed = copy.deepcopy(spec)
            changed['measurement'][key] = value
            with self.subTest(key=key), self.assertRaises(rsie_core.WorkflowError):
                self.create(changed)
        self.create(self.task_spec())
        with self.assertRaises(rsie_core.WorkflowError):
            self.create(spec)
        receipt = host.deliver(self.config, 'codex', 'ordinary-1', 'project', 'evidence/delivery.json')
        self.assertNotIn('protocol', receipt)
        # A legacy delivery cannot acquire qualification merely by echoing protocol fields.
        result = {'delivery_sha256': receipt['receipt_sha256'], 'agent_id': 'protocol-test',
            'host': 'codex', 'surface': 'text', 'task_id': 'ordinary-1', 'project': 'project',
            'observation_id': 'legacy', 'method_versions': {
                k: {'id': v['id'], 'sha256': v['sha256']} for k, v in receipt['methods'].items()},
            'method_step': 'fixture', 'visible_output': 'fixture', 'source_before_judgment': 'success',
            'source_available': True, 'corrections': 0, 'reminders': 0, 'phase': 'baseline',
            'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256']}
        self.assert_refused_atomically(result)

    def test_direct_observation_cannot_bypass_registered_accounting(self):
        protocol, receipt, result = self.ordinary()
        spec = {'id': 'direct', 'task': 'ordinary-1', 'host': 'codex', 'project': 'project',
            'surface': 'text', 'phase': 'baseline', 'marker': receipt['marker'],
            'evidence': str(self.write('direct.json', result)), 'source_before_judgment': 'success',
            'source_available': True, 'corrections': 0, 'reminders': 0,
            'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256']}
        with self.assertRaisesRegex(rsie_core.WorkflowError, 'host'):
            self.run_core('observe-record', '--file', str(self.write('observation.json', spec)))
        spec.update(id='historical', task='legacy-task')
        observation = self.run_core('observe-record', '--file', str(self.write('observation.json', spec)))
        self.assertFalse(observation['measurement_eligible'])
        self.assertEqual(observation['qualification'], 'legacy-unqualified')

    def test_legacy_history_stays_visible_and_explicitly_unqualified(self):
        state_path = self.root / 'state.json'
        state = json.loads(state_path.read_text())
        state['observations'] = {'historical': {'id': 'historical', 'task': 'old-task',
            'phase': 'baseline', 'measurement_eligible': True, 'evidence': {'path': 'old-source'},
            'corrections': 2, 'source_before_judgment': 'failure'}}
        state_path.write_text(json.dumps(state), encoding='utf8')
        before = state_path.read_bytes()
        record = self.run_core('inspect')['observations']['historical']
        self.assertEqual(record['qualification'], 'legacy-unqualified')
        self.assertFalse(record['measurement_eligible'])
        self.assertEqual(record['corrections'], 2)
        self.assertEqual(state_path.read_bytes(), before)
        self.freeze()
        self.assertEqual(self.run_core('inspect')['observations']['historical'], record)

    def test_captured_source_change_refuses_task_close(self):
        _, _, result = self.ordinary()
        self.capture(result)
        Path(result['source_artifact']).write_text('changed after capture', encoding='utf8')
        before = self.run_core('inspect')
        with self.assertRaisesRegex(rsie_core.WorkflowError, 'changed since read'):
            self.run_core('task-complete', 'ordinary-1', '--note', 'reviewed')
        self.assertEqual(self.run_core('inspect'), before)

    def test_unicode_protocol_cli_has_ascii_safe_json_envelope(self):
        self.freeze()
        env = {**os.environ, 'PYTHONIOENCODING': 'cp1252'}
        # Read a real frozen protocol containing Unicode, under the Windows console encoding.
        protocol = json.loads((self.root / 'protocol.json').read_text())
        protocol.update(id='unicode-v1', version=2, budget='مصدر — equal budget')
        frozen = self.run_core('protocol-freeze', '--file', str(self.write('unicode.json', protocol)))
        completed = subprocess.run([sys.executable, str(ROOT / 'cli.py'), '--config', str(self.config),
                                   'protocol-read', 'unicode-v1'], env=env, capture_output=True)
        self.assertEqual(completed.returncode, 0, completed.stderr.decode('cp1252'))
        envelope = json.loads(completed.stdout.decode('ascii'))
        self.assertEqual(envelope['result']['budget'], protocol['budget'])
        self.create(self.task_spec(frozen))
        delivered = subprocess.run([sys.executable, str(ROOT / 'host.py'), '--config', str(self.config),
            'deliver', '--host', 'codex', '--task', 'ordinary-1', '--project', 'project',
            '--output', 'evidence/unicode.delivery.json'], env=env, capture_output=True)
        self.assertEqual(delivered.returncode, 0, delivered.stdout.decode('cp1252'))
        self.assertEqual(json.loads(delivered.stdout.decode('ascii'))['result']['protocol']['budget'], protocol['budget'])

    def test_replacement_capture_recovers_revised_and_stale_source_task(self):
        _, _, result = self.ordinary()
        result.update(corrections=1, signals=[{'id': 'initial-correction', 'kind': 'correction',
            'diagnosis': 'not-followed', 'observation': 'operator corrected source claim',
            'observation_id': 'ordinary-observation', 'attribution': 'operator',
            'source': result['source_artifact'], 'source_sha256': result['source_sha256']}])
        initial_result = self.write('initial-result.json', result)
        host.capture(self.config, 'evidence/delivery.json', initial_result)
        initial = self.run_core('inspect')['observations']['ordinary-observation']
        unrelated = self.root / 'unrelated.txt'
        unrelated.write_text('separate task acceptance evidence', encoding='utf8')
        self.run_core('task-read', 'ordinary-1', '--path', str(unrelated), '--note', 'independent evidence')
        self.run_core('task-revise', 'ordinary-1', '--file', str(self.write('revise.json', {
            'authority': 'test fixture', 'note': 'confirm scope'})))
        self.run_core('task-brief', 'ordinary-1')
        self.run_core('task-start', 'ordinary-1')
        with self.assertRaisesRegex(rsie_core.WorkflowError, 'experience'):
            self.run_core('task-complete', 'ordinary-1', '--note', 'reviewed')
        Path(result['source_artifact']).write_text('fresh source after revision', encoding='utf8')
        delivery = host.deliver(self.config, 'codex', 'ordinary-1', 'project', 'evidence/replacement.delivery.json')
        replacement = {**result, 'observation_id': 'replacement-1', 'supersedes': 'ordinary-observation',
                       'delivery_sha256': delivery['receipt_sha256'],
                       'source_sha256': hashlib.sha256(Path(result['source_artifact']).read_bytes()).hexdigest()}
        replacement['signals'] = [{**result['signals'][0], 'id': 'replacement-correction',
            'observation_id': 'replacement-1', 'source_sha256': replacement['source_sha256']}]
        initial_result.unlink()
        before = self.run_core('inspect')
        for change in ({'supersedes': 'unrelated'}, {'source_sha256': '0' * 64},
                       {'observation_id': 'ordinary-observation'}, {'phase': 'post-adoption'}):
            with self.subTest(change=change), self.assertRaises(rsie_core.WorkflowError):
                host.capture(self.config, 'evidence/replacement.delivery.json', self.write('invalid-result.json', {**replacement, **change}))
            self.assertEqual(self.run_core('inspect'), before)
        host.capture(self.config, 'evidence/replacement.delivery.json', self.write('replacement-result.json', replacement))
        state = self.run_core('inspect')
        historical = state['observations']['ordinary-observation']
        self.assertEqual(historical['superseded_by'], 'replacement-1')
        self.assertEqual(historical['qualification'], 'superseded-integrated-protocol-v1')
        self.assertFalse(historical['measurement_eligible'])
        self.assertEqual(historical['evidence'], initial['evidence'])
        self.assertEqual(historical['source_artifact'], initial['source_artifact'])
        self.assertEqual(state['signals']['initial-correction']['superseded_by'], 'replacement-1')
        self.assertEqual(state['signals']['initial-correction']['observation_id'], 'ordinary-observation')
        self.assertEqual(state['observations']['replacement-1']['supersedes'], 'ordinary-observation')
        self.assertEqual(sum(o['measurement_eligible'] for o in state['observations'].values()), 1)
        self.assertEqual(state['tasks']['ordinary-1']['experience']['observation_id'], 'replacement-1')
        self.assertEqual({r['path'] for r in state['tasks']['ordinary-1']['evidence']},
                         {str(self.root / 'replacement-result.json'), str(unrelated)})
        latest_delivery = host.deliver(self.config, 'codex', 'ordinary-1', 'project', 'evidence/latest.delivery.json')
        before = self.run_core('inspect')
        with self.assertRaisesRegex(rsie_core.WorkflowError, 'current task experience'):
            host.capture(self.config, 'evidence/latest.delivery.json', self.write('noncurrent-result.json', {
                **replacement, 'observation_id': 'noncurrent-replacement', 'delivery_sha256': latest_delivery['receipt_sha256']}))
        self.assertEqual(self.run_core('inspect'), before)
        self.assertEqual(self.run_core('task-complete', 'ordinary-1', '--note', 'fresh review')['completed'], 'ordinary-1')
        before = self.run_core('inspect')
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, 'evidence/replacement.delivery.json', self.write('closed-result.json', {**replacement, 'observation_id': 'closed-replacement', 'supersedes': 'replacement-1'}))
        self.assertEqual(self.run_core('inspect'), before)

    def test_raw_capture_cannot_tamper_optional_cost_values(self):
        _, receipt, result = self.ordinary()
        evidence = self.write('raw-result.json', result)
        observation = {k: result[k] for k in ('agent_id', 'host', 'surface', 'project', 'phase',
            'protocol_id', 'protocol_sha256', 'source_artifact', 'source_sha256', 'source_before_judgment',
            'source_available', 'corrections', 'reminders', 'method_step', 'visible_output',
            'experience_disposition', 'task_success')}
        observation.update(id=result['observation_id'], task=result['task_id'], marker=receipt['marker'],
            methods=result['method_versions'], evidence=str(evidence), review_minutes=None,
            wall_minutes='unknown', usage='unknown')
        before = self.run_core('inspect')
        for key, fake_value in [('review_minutes', 0), ('wall_minutes', 0), ('usage', 'free')]:
            with self.subTest(key=key), self.assertRaisesRegex(rsie_core.WorkflowError, key):
                self.run_core('host-capture', '--file', str(self.write('raw-capture.json', {
                    'delivery': receipt, 'observation': {**observation, key: fake_value}, 'signals': []})))
            self.assertEqual(self.run_core('inspect'), before)
        recorded = self.run_core('host-capture', '--file', str(self.write('raw-capture.json', {
            'delivery': receipt, 'observation': observation, 'signals': []})))['observation']
        self.assertIsNone(recorded['review_minutes'])
        self.assertEqual(recorded['wall_minutes'], 'unknown')
        self.assertEqual(recorded['usage'], 'unknown')

    def test_cancellation_accounts_for_registered_descendants_and_captured_work(self):
        protocol, _, result = self.ordinary()
        child = self.task_spec(protocol, id='child-1', parent='ordinary-1')
        self.create(child)
        self.run_core('task-brief', 'child-1')
        self.run_core('task-start', 'child-1')
        self.run_core('task-cancel', 'ordinary-1', '--authority', 'operator', '--note', 'withdraw scope')
        state = self.run_core('inspect')
        for task_id in ('ordinary-1', 'child-1'):
            task = state['tasks'][task_id]
            self.assertEqual(task['status'], 'canceled')
            experience = task['experience']
            self.assertEqual(experience['disposition'], 'canceled')
            self.assertEqual(experience['qualification'], 'cancellation-unqualified')
            self.assertEqual(experience['source'], {'route': 'task-cancel', 'authority': 'operator', 'note': 'withdraw scope'})
        captured = state['tasks']['ordinary-1']['experience']
        self.assertIsNone(captured['observation_id'])
        self.assertIsNone(captured['previous_experience'])
        self.assertEqual(captured['accounting'], 'unresolved')
        child_experience = state['tasks']['child-1']['experience']
        self.assertEqual(child_experience['metrics']['corrections'], 'unknown')
        self.assertEqual(child_experience['signal_ids'], 'unknown')
        self.assertEqual(child_experience['accounting'], 'unresolved')
        self.assertEqual(state.get('observations', {}), {})
        self.create(self.task_spec(protocol, id='captured-root'))
        self.run_core('task-brief', 'captured-root')
        self.run_core('task-start', 'captured-root')
        delivery = host.deliver(self.config, 'codex', 'captured-root', 'project', 'evidence/captured.delivery.json')
        result = {**result, 'task_id': 'captured-root', 'observation_id': 'captured-observation',
                  'delivery_sha256': delivery['receipt_sha256']}
        capture_result = self.write('captured-result.json', result)
        host.capture(self.config, 'evidence/captured.delivery.json', capture_result)
        self.run_core('task-cancel', 'captured-root', '--authority', 'operator', '--note', 'stop captured work')
        state = self.run_core('inspect')
        captured = state['tasks']['captured-root']['experience']
        self.assertEqual(captured['accounting'], 'captured')
        self.assertEqual(captured['previous_experience']['observation_id'], 'captured-observation')
        self.assertEqual(captured['metrics']['corrections'], 0)
        observation = state['observations']['captured-observation']
        self.assertFalse(observation['measurement_eligible'])
        self.assertEqual(observation['qualification'], 'canceled-integrated-protocol-v1')
        self.assertEqual(observation['evidence']['path'], str(capture_result))


if __name__ == '__main__':
    unittest.main()
