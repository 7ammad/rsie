import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / 'mistake_pipeline.py'


class MistakePipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.profile('a', 'agent-a')
        self.source = self.root / 'codex.jsonl'
        self.record = dict(id='mis-1', agent_id='codex', recurrence_key='claimed-done-without-proof',
                           actual='Said complete without verification', correction='Verify before claiming complete.',
                           model=None, status='open', occurred_at='2026-10-07')
        self.write_source([self.record])

    def profile(self, folder, agent):
        path = self.root / folder / 'config.json'
        path.parent.mkdir()
        path.write_text(json.dumps(dict(agent_id=agent, state_path='state.json',
                                       evidence_dir='evidence', methods_path='methods.json')))
        return path

    def write_source(self, rows):
        self.source.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf8')

    def cli(self, *args, config=None, ok=True):
        result = subprocess.run([sys.executable, str(SCRIPT), '--config', str(config or self.config), *args],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_import_idempotent_preserves_provenance_and_unknowns(self):
        self.assertEqual(self.cli('import', '--source', str(self.source))['result']['imported'], 1)
        self.assertEqual(self.cli('import', '--source', str(self.source))['result']['imported'], 0)
        shown = self.cli('list')['result']
        self.assertEqual(shown['records'][0]['record']['model'], None)
        self.assertEqual(shown['records'][0]['record']['actual'], self.record['actual'])
        self.assertEqual(shown['rules'][0]['corrections'], [self.record['correction']])
        self.assertEqual(shown['rules'][0]['disposition'], 'untriaged')
        self.assertEqual(len(shown['sources'][0]['sha256']), 64)

    def test_changed_and_missing_source_retains_history(self):
        self.cli('import', '--source', str(self.source))
        changed = {**self.record, 'correction': 'Check evidence before saying complete.'}
        self.write_source([changed])
        update = self.cli('import', '--source', str(self.source))['result']
        self.assertEqual((update['imported'], update['changed']), (0, 1))
        shown = self.cli('list')['result']
        self.assertEqual(len(shown['records']), 1)
        self.assertEqual(shown['records'][0]['history'][0]['record']['correction'], self.record['correction'])
        self.assertEqual(shown['rules'][0]['corrections'], [changed['correction']])
        self.source.unlink()
        self.cli('import', '--source', str(self.source))
        missing = self.cli('list')['result']
        self.assertEqual(len(missing['records']), 1)
        self.assertEqual(missing['sources'][0]['freshness'], 'missing')

    def test_duplicate_and_malformed_rows_are_accounted_without_inflation(self):
        marker = {**self.record, 'id': 'mis-2', 'status': 'duplicate'}
        self.write_source([self.record, self.record, marker])
        imported = self.cli('import', '--source', str(self.source))['result']
        self.assertEqual((imported['imported'], imported['duplicate_rows'], imported['duplicate_markers'], imported['active_records']), (2, 1, 1, 1))
        shown = self.cli('list')['result']
        self.assertEqual(len(shown['records']), 2)
        self.assertEqual(self.cli('import', '--source', str(self.source))['result']['imported'], 0)
        self.source.write_text(self.source.read_text() + '{oops\n', encoding='utf8')
        failure = self.cli('import', '--source', str(self.source), ok=False)
        self.assertIn('line', failure['error'])
        self.assertEqual(self.cli('list')['result']['records'], shown['records'])
        self.write_source([self.record, {**self.record, 'correction': 'Conflicting correction'}])
        self.assertIn('Conflicting duplicate', self.cli('import', '--source', str(self.source), ok=False)['error'])

    def test_duplicate_across_ledgers_is_reported_with_first_source(self):
        self.cli('import', '--source', str(self.source))
        second = self.root / 'copy.jsonl'
        second.write_text(json.dumps(self.record) + '\n', encoding='utf8')
        result = self.cli('import', '--source', str(second))['result']
        self.assertEqual((result['imported'], result['records']), (0, 1))
        shown = self.cli('list')['result']
        self.assertEqual(len(shown['records']), 1)
        self.assertEqual({p['path'] for p in shown['records'][0]['provenance']}, {str(self.source), str(second)})
        self.assertEqual((shown['counts']['raw_rows'], shown['counts']['duplicate_rows'],
                          shown['counts']['active_records']), (2, 1, 1))

    def test_directory_file_overlap_counts_once_and_can_refresh_revision(self):
        folder = self.root / 'ledgers'
        folder.mkdir()
        source = folder / 'a.jsonl'
        source.write_text(json.dumps(self.record) + '\n')
        self.cli('import', '--source', str(folder))
        result = self.cli('import', '--source', str(source))['result']
        self.assertEqual((result['raw_rows'], result['duplicate_rows'], result['active_records']), (1, 0, 1))
        source.write_text(json.dumps({**self.record, 'correction': 'Revised correction'}) + '\n')
        result = self.cli('import', '--source', str(source))['result']
        self.assertEqual((result['changed'], result['raw_rows'], result['active_records']), (1, 1, 1))
        self.cli('export')
        shown = self.cli('list')['result']
        self.assertEqual(len(shown['sources']), 1)
        self.assertEqual(len(shown['records'][0]['provenance']), 1)

    def test_empty_directory_snapshot_retains_removed_records(self):
        folder = self.root / 'ledgers'
        folder.mkdir()
        source = folder / 'a.jsonl'
        source.write_text(json.dumps(self.record) + '\n')
        self.cli('import', '--source', str(folder))
        source.unlink()
        result = self.cli('import', '--source', str(folder))['result']
        self.assertEqual((result['raw_rows'], result['active_records'], result['retained_missing']), (0, 0, 1))
        self.assertEqual(self.cli('list')['result']['records'][0]['record'], self.record)

    def test_known_deleted_file_refreshes_overlapping_scopes_and_rejects_typo(self):
        self.cli('import', '--source', str(self.source))
        self.cli('import', '--source', str(self.root))
        self.source.unlink()
        result = self.cli('import', '--source', str(self.source))['result']
        self.assertEqual((result['raw_rows'], result['retained_missing']), (0, 1))
        self.assertFalse(self.cli('list')['result']['records'][0]['source_present'])
        self.cli('export')
        self.cli('import', '--source', str(self.root / 'never-imported.jsonl'), ok=False)

    def test_unicode_correction_survives_windows_redirected_output(self):
        correction = 'تحقق من الدليل — vérifier les résultats'
        self.write_source([{**self.record, 'correction': correction}])
        self.cli('import', '--source', str(self.source))
        self.assertEqual(self.cli('list')['result']['records'][0]['record']['correction'], correction)

    def test_cross_source_conflicting_identity_refuses_atomically(self):
        self.cli('import', '--source', str(self.source))
        before = self.cli('list')['result']
        second = self.root / 'conflict.jsonl'
        second.write_text(json.dumps({**self.record, 'correction': 'Conflicting correction'}) + '\n')
        self.cli('import', '--source', str(second), ok=False)
        self.assertEqual(self.cli('list')['result'], before)

    def test_source_agent_groups_and_workspaces_are_separate(self):
        other = {**self.record, 'id': 'mis-2', 'agent_id': 'claude'}
        self.write_source([self.record, other])
        self.cli('import', '--source', str(self.source))
        shown = self.cli('list')['result']
        self.assertEqual(shown['agent_id'], 'agent-a')
        self.assertEqual({g['source_agent'] for g in shown['rules']}, {'codex', 'claude'})
        config_b = self.profile('b', 'agent-b')
        self.assertEqual(self.cli('list', config=config_b)['result']['records'], [])
        self.cli('import', '--source', str(self.source), config=config_b)
        self.assertEqual(len(self.cli('list', config=config_b)['result']['records']), 2)

    def test_triage_and_candidate_export_require_fresh_source_and_no_overwrite(self):
        self.cli('import', '--source', str(self.source))
        group = self.cli('list')['result']['rules'][0]['id']
        spec = self.root / 'triage.json'
        spec.write_text(json.dumps(dict(disposition='candidate', diagnosis='unknown', reason='Recurring unsupported completion claims',
                                        action='Verify the completion claim', acceptance_check='Completion claim links a passing check',
                                        links=[])))
        self.cli('triage', group, '--file', str(spec))
        output = self.root / 'candidate.json'
        self.source.write_text(self.source.read_text() + '\n', encoding='utf8')
        self.cli('export', group, '--output', str(output), ok=False)
        self.assertFalse(output.exists())
        self.cli('import', '--source', str(self.source))
        self.cli('export', group, '--output', str(output))
        candidate = json.loads(output.read_text())
        self.assertEqual(candidate['corrections'], [self.record['correction']])
        self.assertFalse(candidate['adopted'])
        self.assertIsNone(candidate['improved'])
        self.assertEqual(candidate['sources'][0]['record_id'], 'mis-1')
        self.cli('export', group, '--output', str(output), ok=False)
        self.assertEqual(json.loads(output.read_text()), candidate)

    def test_triage_requires_action_or_reason_and_acceptance(self):
        self.cli('import', '--source', str(self.source))
        group = self.cli('list')['result']['rules'][0]['id']
        spec = self.root / 'triage.json'
        spec.write_text(json.dumps(dict(disposition='defer', diagnosis='unknown', links=[])))
        self.cli('triage', group, '--file', str(spec), ok=False)
        self.assertEqual(self.cli('list')['result']['rules'][0]['disposition'], 'untriaged')
        spec.write_text(json.dumps(dict(disposition='defer', diagnosis='unknown', reason='Awaiting evidence',
                                        acceptance_check='Reassess when evidence arrives', links=[])))
        self.cli('triage', group, '--file', str(spec))
        self.assertEqual(self.cli('list')['result']['rules'][0]['disposition'], 'defer')

    def test_new_group_evidence_invalidates_triage_but_hash_refresh_does_not(self):
        self.cli('import', '--source', str(self.source))
        group = self.cli('list')['result']['rules'][0]['id']
        self.cli('triage', group, '--disposition', 'candidate', '--diagnosis', 'unknown',
                 '--action', 'Verify claim', '--acceptance-check', 'Linked passing check exists', '--reason', 'Repeat risk')
        self.write_source([self.record, {**self.record, 'id': 'mis-2'}])
        self.cli('import', '--source', str(self.source))
        self.assertEqual(self.cli('export')['result']['rules'], [])
        self.assertEqual(self.cli('export')['result']['unresolved'], [group])
        self.cli('triage', group, '--disposition', 'candidate', '--diagnosis', 'unknown',
                 '--action', 'Verify claim', '--acceptance-check', 'Linked passing check exists', '--reason', 'Reviewed new evidence')
        self.assertEqual(len(self.cli('list')['result']['rules'][0]['history']), 1)

    def test_directory_removal_and_malformed_file_are_atomic(self):
        folder = self.root / 'ledgers'
        folder.mkdir()
        a = folder / 'a.jsonl'
        b = folder / 'b.jsonl'
        a.write_text(json.dumps(self.record) + '\n')
        b.write_text(json.dumps({**self.record, 'id': 'mis-2'}) + '\n')
        self.cli('import', '--source', str(folder))
        before = self.cli('list')['result']['records']
        a.write_text(json.dumps({**self.record, 'correction': 'New correction'}) + '\n')
        b.write_text('{invalid\n')
        self.cli('import', '--source', str(folder), ok=False)
        self.assertEqual(self.cli('list')['result']['records'], before)
        b.unlink()
        self.cli('export', ok=False)
        result = self.cli('import', '--source', str(folder))['result']
        self.assertEqual((result['active_records'], result['retained_missing']), (1, 1))

    def test_identity_lock_unknowns_and_provenance_cannot_be_forged(self):
        self.write_source([{**self.record, 'correction': None}])
        self.cli('import', '--source', str(self.source))
        group = self.cli('list')['result']['rules'][0]['id']
        spec = self.root / 'triage.json'
        spec.write_text(json.dumps(dict(disposition='candidate', diagnosis='unknown', action='Verify',
                                        acceptance_check='Evidence exists', reason='Test', corrections=['Invented'])))
        self.cli('triage', group, '--file', str(spec), ok=False)
        lock = self.config.parent / 'state.mistakes.json.lock'
        lock.write_text('owned')
        self.cli('import', '--source', str(self.source), ok=False)
        self.assertEqual(lock.read_text(), 'owned')
        lock.unlink()
        spec.write_text(json.dumps(dict(disposition='candidate', diagnosis='unknown', action='Verify',
                                        acceptance_check='Evidence exists', reason='Test', links=['invented'])))
        self.cli('triage', group, '--file', str(spec), ok=False)
        self.cli('triage', group, '--disposition', 'candidate', '--diagnosis', 'unknown', '--action', 'Verify',
                 '--acceptance-check', 'Evidence exists', '--reason', 'Test')
        self.cli('export', ok=False)
        raw = json.loads(self.config.read_text())
        raw['agent_id'] = 'agent-b'
        self.config.write_text(json.dumps(raw))
        self.cli('list', ok=False)

    def test_paths_are_config_relative_from_relocated_cwd(self):
        self.cli('import', '--source', '../codex.jsonl')
        group = self.cli('list')['result']['rules'][0]['id']
        spec = self.config.parent / 'triage.json'
        spec.write_text(json.dumps(dict(disposition='candidate', diagnosis='unknown', action='Verify',
                                        acceptance_check='Evidence exists', reason='Test')))
        self.cli('triage', group, '--file', 'triage.json')
        self.cli('export', group, '--output', 'candidate.json')
        self.assertTrue((self.config.parent / 'candidate.json').exists())

    def test_explicit_source_agent_is_provenance_and_group_boundary(self):
        self.write_source([{**self.record, 'agent_id': None}])
        self.cli('import', '--source', str(self.source), '--source-agent', 'codex')
        group = self.cli('list')['result']['rules'][0]
        self.assertEqual(group['source_agent'], 'codex')
        self.assertIsNone(self.cli('list')['result']['records'][0]['record']['agent_id'])

    def test_export_revalidates_core_reference_after_triage(self):
        self.cli('import', '--source', str(self.source))
        group = self.cli('list')['result']['rules'][0]['id']
        core = self.config.parent / 'state.json'
        core.write_text(json.dumps(dict(schema=2, agent_id='agent-a', tasks={'t1': {'id': 't1'}})))
        spec = self.root / 'triage.json'
        spec.write_text(json.dumps(dict(disposition='candidate', diagnosis='unknown', action='Verify',
                                        acceptance_check='Evidence exists', reason='Test', links=[dict(kind='tasks', id='t1')])))
        self.cli('triage', group, '--file', str(spec))
        core.write_text(json.dumps(dict(schema=2, agent_id='agent-a', tasks={})))
        self.cli('export', ok=False)


if __name__ == '__main__':
    unittest.main()
