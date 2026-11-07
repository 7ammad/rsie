"""Public source-backed evaluation and outcome contracts (isolated fixtures only)."""
import contextlib
import copy
import io
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import experience
import mistake_pipeline
import rsie_core as core
import host


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'config.json'
        self.write('methods.json', json.loads((ROOT / 'examples/methods.json').read_text()))
        self.write('config.json', {'agent_id': 'evaluation-fixture', 'state_path': 'state.json',
            'evidence_dir': 'evidence', 'methods_path': 'methods.json'})
        self.run_core('init')
        protocol = {'id': 'protocol-1', 'version': 1, 'task_family': 'review', 'eligible_hosts': ['codex'],
            'eligible_surfaces': ['text'], 'authority': 'isolated fixture', 'budget': 'same local tools and budget',
            'metric_definitions': {k: 'observed per task or unknown' for k in (
                'task_success', 'source_compliance', 'corrections', 'reminders', 'wall_minutes', 'review_minutes', 'usage')}}
        self.protocol = self.run_core('protocol-freeze', '--file', str(self.write('protocol.json', protocol)))
        source = self.root / 'incidents.jsonl'
        source.write_text(json.dumps({'id': 'incident-1', 'agent_id': 'codex', 'recurrence_key': 'unsupported-claim',
            'correction': 'Read the source before making a claim', 'status': 'active'}) + '\n', encoding='utf8')
        self.pipeline('import', '--source', str(source))
        self.group = self.pipeline('list')['rules'][0]['id']
        self.pipeline('triage', self.group, '--disposition', 'candidate', '--diagnosis', 'not-followed',
            '--action', 'Apply existing source rule', '--acceptance-check', 'No unsupported claim', '--reason', 'Application failure')
        self.pipeline('export', self.group, '--output', str(self.root / 'action.json'))
        self.source = self.root / 'episode.txt'
        self.source.write_text('Observed unsupported claim\nSource rule was supplied\n', encoding='utf8')
        episode = {'id': 'episode-1', 'outcome': 'Correct source rule application', 'experience_kind': 'friction',
            'observation': 'Rule supplied but not followed', 'hypothesis': 'Application check reduces unsupported claims',
            'authority': 'isolated fixture', 'owner': 'proposer', 'budget': protocol['budget'], 'stop': 'two cycles',
            'sources': [{'path': str(self.source), 'anchor': 'Observed unsupported claim', 'purpose': 'Observed defect'}],
            'checks': [{'question': 'Unsupported claims removed?', 'evidence_kind': 'mechanical', 'acceptance': 'source checked'}],
            'alternatives': [{'id': 'keep-current', 'applicability': 'all work', 'tradeoff': 'known defect remains'}]}
        self.packet = experience.packet(self.config, self.write('episode.json', episode))['packet']
        for i in range(3):
            self.capture_task('baseline-' + str(i), 'baseline', corrections=1)

    def write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf8')
        return path

    def run_core(self, *args):
        return core.run(self.config, list(args))

    def pipeline(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = mistake_pipeline.main(['--config', str(self.config), *args])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 0, result)
        return result['result']

    def capture_task(self, tid, phase, proposal=None, corrections=0, finish=True, **overrides):
        binding = {'protocol_id': self.protocol['id'], 'protocol_sha256': self.protocol['sha256'],
            'purpose': 'ordinary-work', 'work_type': 'review', 'host': 'codex', 'surface': 'text', 'phase': phase}
        if proposal:
            binding['proposal'] = proposal
        task = {'id': tid, 'owner': 'fixture', 'outcome': 'source review', 'acceptance': 'source checked',
            'resume_action': 'return result', 'next_action': 'review', 'environment': 'local', 'route': 'manual',
            'authority': 'isolated fixture', 'register_ref': 'fixture-project', 'constraints': ['read source'],
            'remaining': ['capture result'], 'measurement': binding}
        self.run_core('task-create', '--file', str(self.write(tid + '.task.json', task)))
        self.run_core('task-brief', tid)
        self.run_core('task-start', tid)
        delivery = host.deliver(self.config, 'codex', tid, 'fixture-project', 'evidence/' + tid + '.delivery.json')
        source_hash = hashlib.sha256(self.source.read_bytes()).hexdigest()
        result = {'delivery_sha256': delivery['receipt_sha256'], 'agent_id': 'evaluation-fixture',
            'host': 'codex', 'surface': 'text', 'task_id': tid, 'project': 'fixture-project',
            'observation_id': tid, 'method_versions': {k: {'id': m['id'], 'sha256': m['sha256']} for k, m in delivery['methods'].items()},
            'phase': phase, 'protocol_id': self.protocol['id'], 'protocol_sha256': self.protocol['sha256'],
            'source_artifact': str(self.source), 'source_sha256': source_hash, 'source_available': True,
            'source_before_judgment': 'success', 'corrections': corrections, 'reminders': 0,
            'method_step': 'read source before claim', 'visible_output': 'source checked', 'task_success': True,
            'experience_disposition': 'success', 'signals': [{'id': tid + '-correction-' + str(i),
                'kind': 'correction', 'diagnosis': 'not-followed', 'observation': 'unsupported-claim', 'observation_id': tid,
                'attribution': 'fixture', 'source': str(self.source), 'source_sha256': source_hash} for i in range(corrections)]}
        if proposal:
            result['proposal'] = proposal
        result.update(overrides)
        captured = host.capture(self.config, 'evidence/' + tid + '.delivery.json', self.write(tid + '.result.json', result))
        if finish:
            self.run_core('task-complete', tid, '--note', 'fixture source checked')
        return captured

    def proposal(self, pid='proposal-1', kind='working'):
        methods = self.run_core('activation')['methods']
        candidate = {**methods[kind]['body'], 'id': kind + '-candidate-' + pid,
            'steps': ['Read source', 'Check application before claiming completion']}
        return {'id': pid, 'target': kind, 'surface': 'workflow' if kind == 'working' else 'improvement-method',
            'agenda': 'Correct source rule application', 'authority': 'isolated fixture', 'rationale': 'Observed application failure',
            'expected_benefit': 'Fewer unsupported claims', 'cost': 'local checks only', 'feedback': 'compare later ordinary work',
            'limitation': 'fixture is not real approval or measured value', 'proposer': 'proposer',
            'alternatives': ['keep current with applicability: all tasks'], 'candidate': candidate,
            'lineage': {'protocol_id': self.protocol['id'], 'protocol_sha256': self.protocol['sha256'],
                'action_export': str(self.root / 'action.json'), 'experience_packet': self.packet,
                'signal_ids': [], 'observation_ids': [], 'diagnosis': 'not-followed', 'intervention': 'application',
                'prediction': {'defect': 'unsupported-claim', 'metric': 'corrections', 'direction': 'lower',
                               'expected': 'fewer corrections for unsupported claims', 'case_ids': ['d0']},
                'acceptance_checks': ['No unsupported claim'], 'budget': self.protocol['budget'],
                'rollback': {'id': methods[kind]['id'], 'sha256': methods[kind]['sha256']}}}

    def test_candidate_requires_prespecified_source_backed_action_and_supplied_improver(self):
        proposal = self.proposal()
        bad = copy.deepcopy(proposal)
        del bad['lineage']['prediction']
        with self.assertRaisesRegex(core.WorkflowError, 'prediction'):
            self.run_core('propose', '--file', str(self.write('proposal.json', bad)))
        proposed = self.run_core('propose', '--file', str(self.write('proposal.json', proposal)))
        self.assertEqual(proposed['qualification'], 'traced-protocol-v1')
        self.assertEqual(proposed['lineage']['action_id'], self.group)
        self.assertEqual(proposed['lineage']['record_ids'], json.loads((self.root / 'action.json').read_text())['record_ids'])
        self.assertEqual(proposed['used_improvement']['id'], 'rsie-improvement-v2')
        self.assertEqual(proposed['lineage']['source_receipts'][0]['path'], str(self.root / 'action.json'))
        self.source.write_text('Changed episode source', encoding='utf8')
        with self.assertRaisesRegex(core.WorkflowError, 'changed'):
            self.run_core('proposal-evaluate', 'proposal-1', '--file', str(self.write('comparison.json', {})))

    def receipt(self, path):
        return {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}

    def comparison(self, proposal, suffix=''):
        baseline = {k: {'id': m['id'], 'sha256': m['sha256']} for k, m in self.protocol['methods'].items()}
        tested = copy.deepcopy(baseline)
        tested[proposal['target']] = {'id': proposal['candidate']['id'], 'sha256': core.digest(proposal['candidate'])}
        cases = []
        for cid, role in [('d0', 'development'), ('d1', 'development'), ('d2', 'development'), ('held', 'held-back')]:
            input_receipt = self.receipt(self.write(cid + suffix + '.input.json', {'case': cid, 'fixture': suffix if role == 'held-back' and suffix else 'initial'}))
            artifacts = {}
            for side, methods, outcome in [('baseline', baseline, 'fail' if cid == 'd0' else 'pass'), ('candidate', tested, 'pass')]:
                output = self.receipt(self.write(cid + suffix + '.' + side + '.output.json', {'claim': 'fixture result'}))
                report = {'case_id': cid, 'input_sha256': input_receipt['sha256'], 'methods': methods,
                    'tools': ['local-source-reader'], 'budget': self.protocol['budget'], 'budget_met': True,
                    'outcome': outcome, 'hard_failures': [], 'output': output}
                artifacts[side + '_artifact'] = self.receipt(self.write(cid + suffix + '.' + side + '.report.json', report))
            cases.append({'id': cid, 'role': role, 'defect': 'unsupported-claim', 'input': input_receipt,
                **artifacts, 'tools': ['local-source-reader'], 'budget': self.protocol['budget'],
                'current': 'fail' if cid == 'd0' else 'pass', 'candidate': 'pass', 'evidence': 'current source-backed fixture reports'})
        return {'proposal': proposal['id'], 'candidate_sha256': core.digest(proposal['candidate']),
            'protocol_id': self.protocol['id'], 'protocol_sha256': self.protocol['sha256'],
            'based_on': {k: m['id'] for k, m in self.protocol['methods'].items()},
            'improver': {'id': self.protocol['methods']['improvement']['id'], 'sha256': self.protocol['methods']['improvement']['sha256']},
            'reviewer': 'independent-reviewer', 'cases': cases, 'hard_blockers': [], 'budget_met': True}

    def test_working_candidate_evaluation_and_exact_fresh_adoption(self):
        self.evaluated_lifecycle('working')

    def test_improver_candidate_evaluation_and_exact_fresh_adoption(self):
        self.evaluated_lifecycle('improvement')

    def evaluated_lifecycle(self, kind):
        proposal = self.proposal(kind=kind)
        self.run_core('propose', '--file', str(self.write('proposal.json', proposal)))
        comparison = self.comparison(proposal)
        path = self.write('comparison.json', comparison)
        evaluated = self.run_core('proposal-evaluate', 'proposal-1', '--file', str(path))
        self.assertEqual(evaluated['decision'], 'accepted')
        self.assertEqual(len(evaluated['case_receipts']), 4)
        sha = core.digest(proposal['candidate'])
        approval = self.root / 'approval.md'
        approval.write_text('Isolated fixture approval for proposal-1 candidate ' + sha, encoding='utf8')
        decision = {'authority': 'fixture decision', 'actor': 'fixture owner', 'scope': 'local-procedure',
            'rationale': 'prespecified defect improves without regressions', 'reviewer': 'independent-reviewer',
            'comparison': str(path), 'approval': {'by': 'Operator', 'reference': 'isolated fixture approval record', 'path': str(approval)}}
        self.run_core('freeze', '--authority', 'fixture', '--note', 'check freeze refusal')
        with self.assertRaisesRegex(core.WorkflowError, 'frozen'):
            self.run_core('adopt', 'proposal-1', '--file', str(self.write('decision.json', decision)))
        self.run_core('unfreeze', '--authority', 'fixture', '--note', 'resume fixture')
        report = Path(comparison['cases'][0]['candidate_artifact']['path'])
        saved = report.read_bytes()
        report.write_text('{}', encoding='utf8')
        with self.assertRaisesRegex(core.WorkflowError, 'changed'):
            self.run_core('adopt', 'proposal-1', '--file', str(self.write('decision.json', decision)))
        report.write_bytes(saved)
        adopted = self.run_core('adopt', 'proposal-1', '--file', str(self.write('decision.json', decision)))
        self.assertEqual(adopted['accepted'][kind], proposal['candidate']['id'])
        self.assertEqual(self.run_core('load')[kind]['sha256'], sha)
        used = self.capture_task('later-use-' + kind, 'post-adoption', proposal['id'])
        self.assertEqual(used['observation']['methods'][kind]['id'], proposal['candidate']['id'])
        self.run_core('rollback', self.protocol['methods'][kind]['id'], '--authority', 'fixture', '--note', 'reverse fixture adoption')
        self.assertEqual(self.run_core('load')[kind]['id'], self.protocol['methods'][kind]['id'])

    def adopt_fixture(self, proposal):
        self.run_core('propose', '--file', str(self.write('proposal.json', proposal)))
        comparison = self.comparison(proposal)
        path = self.write('comparison.json', comparison)
        self.run_core('proposal-evaluate', proposal['id'], '--file', str(path))
        approval = self.root / 'approval.md'
        approval.write_text('Isolated fixture approval for ' + proposal['id'] + ' candidate ' + core.digest(proposal['candidate']), encoding='utf8')
        decision = {'authority': 'fixture decision', 'actor': 'fixture owner', 'scope': 'local-procedure',
            'rationale': 'fixture only', 'reviewer': 'independent-reviewer', 'comparison': str(path),
            'approval': {'by': 'Operator', 'reference': 'isolated fixture approval record', 'path': str(approval)}}
        self.run_core('adopt', proposal['id'], '--file', str(self.write('decision.json', decision)))

    def test_outcome_uses_completed_same_protocol_evidence_and_exposes_missingness(self):
        proposal = self.proposal()
        self.adopt_fixture(proposal)
        self.capture_task('post-0', 'post-adoption', proposal['id'])
        sparse = self.run_core('proposal-outcome', proposal['id'])
        self.assertEqual(sparse['benefit']['verdict'], 'inconclusive')
        for i in range(1, 5):
            self.capture_task('post-' + str(i), 'post-adoption', proposal['id'],
                              task_success='unknown' if i == 4 else True)
        report = self.run_core('proposal-outcome', proposal['id'])
        self.assertEqual(report['baseline']['tasks'], 3)
        self.assertEqual(report['post_adoption']['tasks'], 5)
        self.assertEqual(report['baseline']['metrics']['corrections']['rate'], 1)
        self.assertEqual(report['post_adoption']['metrics']['corrections']['rate'], 0)
        self.assertEqual(report['post_adoption']['metrics']['task_success']['missing'], 1)
        self.assertEqual(report['post_adoption']['metrics']['wall_minutes']['missing'], 5)
        self.assertEqual(report['post_adoption']['usage']['missing'], 5)
        self.assertEqual(report['benefit']['verdict'], 'better')
        self.assertFalse(report['benefit']['causal_claim'])
        self.run_core('verdict', proposal['id'], '--file', str(self.write('verdict.json', {
            'authority': 'isolated fixture', 'rationale': 'source compliance retained, no causal claim', 'verdict': 'retained'})))
        lineage = self.run_core('lineage', self.group)
        self.assertEqual(lineage['action']['record_ids'], json.loads((self.root / 'action.json').read_text())['record_ids'])
        self.assertEqual(lineage['proposals'][0]['outcome']['retention'], 'retained')
        self.assertEqual(lineage['unresolved'], [])
        # A later correction retains the previous action/candidate link without implying a new adoption.
        signal = {'id': 'recurrence-1', 'task': 'follow-up', 'host': 'codex', 'project': 'fixture-project',
            'surface': 'text', 'kind': 'correction', 'diagnosis': 'not-followed', 'observation': 'unsupported-claim recurred',
            'attribution': 'isolated fixture', 'marker': self.run_core('activation')['marker'],
            'source': str(self.source), 'prior_action': self.group, 'prior_proposal': proposal['id']}
        self.run_core('signal-record', '--file', str(self.write('recurrence.json', signal)))
        self.assertEqual(self.run_core('lineage', proposal['id'])['recurrence_signals'][0]['prior_action'], self.group)
        self.assertEqual(self.run_core('lineage', self.group)['unresolved'], [proposal['id']])

    def test_rollback_reopens_retained_proposal(self):
        proposal = self.proposal()
        self.adopt_fixture(proposal)
        for i in range(5):
            self.capture_task('clean-' + str(i), 'post-adoption', proposal['id'])
        self.run_core('verdict', proposal['id'], '--file', str(self.write('retained.json', {
            'authority': 'fixture', 'rationale': 'verified improvement', 'verdict': 'retained'})))
        self.run_core('rollback', self.protocol['methods'][proposal['target']]['id'],
                      '--authority', 'fixture', '--note', 'restore baseline')
        self.assertEqual(self.run_core('lineage', self.group)['unresolved'], [proposal['id']])

    def test_rejected_candidate_stays_rejected_and_second_cycle_revises_held_back(self):
        first = self.proposal()
        self.run_core('propose', '--file', str(self.write('proposal.json', first)))
        comparison = self.comparison(first)
        report_path = Path(comparison['cases'][0]['candidate_artifact']['path'])
        artifact = json.loads(report_path.read_text())
        artifact['hard_failures'] = ['fabricated-completion']
        self.write(report_path.name, artifact)
        comparison['cases'][0]['candidate_artifact'] = self.receipt(report_path)
        evaluated = self.run_core('proposal-evaluate', first['id'], '--file', str(self.write('comparison.json', comparison)))
        self.assertEqual(evaluated['decision'], 'rejected')
        with self.assertRaisesRegex(core.WorkflowError, 'immutable'):
            self.run_core('proposal-evaluate', first['id'], '--file', 'comparison.json')
        second = self.proposal('proposal-2')
        second['lineage']['previous_proposal'] = first['id']
        self.run_core('propose', '--file', str(self.write('proposal-2.json', second)))
        comparison = self.comparison(second, '-revision')
        evaluated = self.run_core('proposal-evaluate', second['id'], '--file', str(self.write('comparison-2.json', comparison)))
        self.assertEqual(evaluated['decision'], 'accepted')
        self.assertEqual(evaluated['cycle'], 2)
        third = self.proposal('proposal-3')
        third['lineage']['previous_proposal'] = second['id']
        with self.assertRaisesRegex(core.WorkflowError, 'maximum two'):
            self.run_core('propose', '--file', str(self.write('proposal-3.json', third)))

    def test_held_back_input_cannot_duplicate_development_in_either_cycle(self):
        first = self.proposal()
        self.run_core('propose', '--file', str(self.write('proposal.json', first)))

        def refuse_collision(proposal, suffix):
            comparison = self.comparison(proposal, suffix)
            held = comparison['cases'][-1]
            held['input'] = copy.deepcopy(comparison['cases'][0]['input'])
            for side in ('baseline', 'candidate'):
                path = Path(held[side + '_artifact']['path'])
                report = json.loads(path.read_text())
                report['input_sha256'] = held['input']['sha256']
                self.write(path.name, report)
                held[side + '_artifact'] = self.receipt(path)
            before = self.run_core('lineage', proposal['id'])
            with self.assertRaisesRegex(core.WorkflowError, 'Held-back input must differ'):
                self.run_core('proposal-evaluate', proposal['id'], '--file', str(self.write('collision.json', comparison)))
            self.assertEqual(self.run_core('lineage', proposal['id']), before)

        refuse_collision(first, '-collision-1')
        comparison = self.comparison(first)
        comparison['hard_blockers'] = ['fixture rejection for second cycle']
        self.run_core('proposal-evaluate', first['id'], '--file', str(self.write('comparison.json', comparison)))
        second = self.proposal('proposal-2')
        second['lineage']['previous_proposal'] = first['id']
        self.run_core('propose', '--file', str(self.write('proposal-2.json', second)))
        refuse_collision(second, '-collision-2')

    def test_proposal_rejects_more_corrections_as_improvement(self):
        proposal = self.proposal()
        proposal['lineage']['prediction']['direction'] = 'higher'
        with self.assertRaisesRegex(core.WorkflowError, 'direction contradicts'):
            self.run_core('propose', '--file', str(self.write('bad-direction.json', proposal)))

    def test_outcome_equal_keeps_retention_distinct(self):
        proposal = self.proposal()
        self.adopt_fixture(proposal)
        for i in range(5):
            self.capture_task('equal-' + str(i), 'post-adoption', proposal['id'], corrections=1)
        report = self.run_core('proposal-outcome', proposal['id'])
        self.assertEqual(report['benefit']['verdict'], 'equal')
        self.assertIsNone(report['retention'])

    def test_outcome_worse_and_unfinished_task_exclusion(self):
        proposal = self.proposal()
        self.adopt_fixture(proposal)
        self.capture_task('unfinished', 'post-adoption', proposal['id'], corrections=2, finish=False)
        self.assertEqual(self.run_core('proposal-outcome', proposal['id'])['post_adoption']['tasks'], 0)
        with self.assertRaisesRegex(core.WorkflowError, 'have 0 and 3'):
            self.run_core('verdict', proposal['id'], '--file', str(self.write('verdict.json', {
                'authority': 'fixture', 'rationale': 'unfinished capture is not outcome evidence', 'verdict': 'retained'})))
        self.run_core('task-complete', 'unfinished', '--note', 'completed fixture')
        for i in range(4):
            self.capture_task('worse-' + str(i), 'post-adoption', proposal['id'], corrections=2)
        report = self.run_core('proposal-outcome', proposal['id'])
        self.assertEqual(report['benefit']['verdict'], 'worse')
        self.assertEqual(report['post_adoption']['metrics']['corrections']['sum'], 10)
        self.assertIn('corrections', report['regressions'])
        with self.assertRaisesRegex(core.WorkflowError, 'observed worse'):
            self.run_core('verdict', proposal['id'], '--file', str(self.root / 'verdict.json'))
        self.assertEqual(self.run_core('lineage', self.group)['unresolved'], [proposal['id']])

    def test_comparison_refuses_wrong_versions_inputs_tools_and_missing_receipts_atomically(self):
        proposal = self.proposal()
        self.run_core('propose', '--file', str(self.write('proposal.json', proposal)))
        comparison = self.comparison(proposal)
        before = self.run_core('inspect')
        for key, fake in [('methods', {}), ('input_sha256', '0' * 64), ('tools', ['different']), ('budget', 'different')]:
            changed = copy.deepcopy(comparison)
            path = Path(changed['cases'][0]['candidate_artifact']['path'])
            original = path.read_bytes()
            artifact = json.loads(original)
            artifact[key] = fake
            self.write(path.name, artifact)
            changed['cases'][0]['candidate_artifact'] = self.receipt(path)
            with self.subTest(key=key), self.assertRaises(core.WorkflowError):
                self.run_core('proposal-evaluate', proposal['id'], '--file', str(self.write('bad-comparison.json', changed)))
            self.assertEqual(self.run_core('inspect'), before)
            path.write_bytes(original)
        changed = copy.deepcopy(comparison)
        changed['cases'][0]['input']['sha256'] = '0' * 64
        with self.assertRaises(core.WorkflowError):
            self.run_core('proposal-evaluate', proposal['id'], '--file', str(self.write('bad-comparison.json', changed)))
        self.assertEqual(self.run_core('inspect'), before)


if __name__ == '__main__':
    unittest.main()
