"""loop.py end to end: transcript -> judged record -> guard events -> scorecard -> standing corrections."""
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import loop  # noqa: E402


def transcript(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows), encoding='utf-8')


class LoopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledgers = loop.ledgers_dir(self.root / 'ledgers')
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        transcript(self.root / 'claude' / 'proj' / 's1.jsonl', [
            {'type': 'assistant', 'timestamp': now, 'message': {'content': [{'type': 'text', 'text': 'Created ../app-feature.'}]}},
            {'type': 'user', 'uuid': 'u1', 'timestamp': now, 'origin': {'kind': 'human'},
             'message': {'content': 'Why did you put the worktree beside the repo again? I told you it goes in .worktrees.'}},
            {'type': 'assistant', 'timestamp': now, 'message': {'content': [{'type': 'text', 'text': 'Moved it.'}]}},
            {'type': 'user', 'uuid': 'u2', 'timestamp': now, 'origin': {'kind': 'human'},
             'message': {'content': 'Amazing work, I love it.'}},
        ])
        self.calls = []

    def judge(self, items, **kwargs):
        self.calls.append([i['id'] for i in items])
        return {i['id']: {'verdict': 'real', 'actual': 'Created the worktree beside the repository instead of inside it.',
                          'expected': 'Create every worktree under the project .worktrees folder.',
                          'key': 'ignored-standing-rule', 'topic': 'worktree-outside-project'} for i in items}

    def run_intake(self, judge=True):
        return loop.intake(self.ledgers, 2, self.root / 'claude', None, judge=judge, judge_fn=self.judge)

    def test_intake_judges_once_and_appends_described_records(self):
        waiting = self.run_intake(judge=False)
        self.assertEqual((waiting['candidates'], waiting['pending_judge'], waiting['appended']), (1, 1, 0))
        first = self.run_intake()
        self.assertEqual((first['judged_real'], first['appended']), (1, 1))
        again = self.run_intake()
        self.assertEqual(again['appended'], 0)
        self.assertEqual(len(self.calls), 1)  # praise was screened out; the correction was judged once
        records = loop.load_records(self.ledgers)
        self.assertEqual([r['topic'] for r in records], ['worktree-outside-project'])
        self.assertIn('.worktrees', records[0]['expected'])

    def test_standing_and_scorecard(self):
        self.run_intake()
        records = loop.load_records(self.ledgers)
        text = loop.standing(records)
        self.assertIn('**worktree-outside-project** (1 in 30 days, 1 total)', text)
        self.assertNotIn('worktree-outside-project', loop.standing(records, [{'status': 'closed', 'topics': ['worktree-outside-project']}]))
        installed = '2026-01-01T00:00:00+00:00'
        fix = {'guard': 'worktree-outside-project', 'title': 'Worktrees inside the project', 'topics': ['worktree-outside-project'],
               'installed_at': installed, 'close_after': 2}
        events = [{'guard': fix['guard'], 'at': '2026-01-0%dT00:00:00+00:00' % d, 'outcome': o}
                  for d, o in ((2, 'block'), (3, 'clean'), (4, 'clean'))]
        (self.ledgers / 'opportunities.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in events), encoding='utf-8')
        fixes = loop.closure.evaluate(self.ledgers, [], [fix])
        self.assertEqual(fixes[0]['status'], 'closed')
        card = loop.scorecard(fixes)
        self.assertIn('| Worktrees inside the project | closed | 2 | 1 | 0 | 0.33 |', card)

    def test_cli_status_runs_on_an_empty_folder(self):
        self.assertEqual(loop.main(['--ledgers', str(self.root / 'empty'), 'status']), 0)
        self.assertEqual(loop.main(['--ledgers', str(self.root / 'empty'), 'standing', '--out', str(self.root / 's.md')]), 0)
        self.assertIn('None recorded yet', (self.root / 's.md').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
