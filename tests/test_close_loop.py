"""Clean intake, mechanical guards and closure (the first loop RSIE closes end to end)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'guards'))
import closure  # noqa: E402
import correction_intake as ci  # noqa: E402
import correction_eval  # noqa: E402


class ScreenTests(unittest.TestCase):
    def test_praise_and_fragments_never_pass(self):
        for text in ("Amazing work, I love it. You keep raising the bar every time.",
                     "However, for what I wanted to say, hmm, I forgot.", "So you keep surprisingly faithful.",
                     "What?", "No, I'm good."):
            self.assertFalse(ci.screen(text)[0], text)

    def test_specific_corrections_pass(self):
        for text in ("How many times have we said the approved service is the one for transcription? Don't forget it again.",
                     "there are tons of folders all named feature-x and thats not what i want, they need to be in one parent folder",
                     "i told you it is not 'Summary' follow the wording and keep the plain company template"):
            self.assertTrue(ci.screen(text)[0], text)

    def test_fixture_recall_floor(self):
        items = correction_eval.load()
        report = correction_eval.score(items, {i['id']: ci.screen(i['text'])[0] for i in items})
        self.assertGreaterEqual(report['recall'], 0.95)
        self.assertEqual(report['by_label']['praise']['kept'], 0)


class DescribedGateTests(unittest.TestCase):
    def test_boilerplate_is_refused(self):
        rec = {'actual': 'Owner corrected Claude in a Claude Code session (x).',
               'expected': "Work as the owner's correction says: stop", 'owner_quote': 'stop'}
        self.assertIsNotNone(ci.described(rec))

    def test_specific_mistake_passes(self):
        rec = {'actual': 'Created seventeen worktree folders as siblings directly under the dev folder.',
               'expected': 'Put every worktree inside the project .worktrees folder as the owner ruled last week.',
               'owner_quote': 'there are tons of folders all named feature-x'}
        self.assertIsNone(ci.described(rec))

    def test_engine_refuses_undescribed_harvest_record(self):
        sys.path.insert(0, str(ROOT))
        import ledger_intake
        bad = {'agent_id': 'claude', 'class': 'other', 'actual': 'Owner corrected Claude in a session (x).',
               'expected': "Work as the owner's correction says: no", 'severity': 2, 'occurred_at': '2026-12-01',
               'recurrence_key': 'misread-owner-intent', 'detected_by': 'transcript-harvest', 'owner_quote': 'no'}
        with self.assertRaises(ValueError):
            ledger_intake.normalise(bad)

    def test_regrades_overlay_without_touching_originals(self):
        recs = [{'id': 'a', 'actual': 'old', 'expected': 'old', 'recurrence_key': 'misread-owner-intent'},
                {'id': 'b', 'actual': 'old', 'expected': 'old', 'recurrence_key': 'misread-owner-intent'},
                {'id': 'c', 'actual': 'kept', 'expected': 'kept', 'recurrence_key': 'overbuilt'}]
        grades = {'a': {'verdict': 'reject', 'reason': 'praise'},
                  'b': {'verdict': 'real', 'actual': 'Did X wrong in the report', 'expected': 'Do Y in the report',
                        'recurrence_key': 'stopped-early', 'topic': 't'}}
        seen = ci.apply_regrades(recs, grades)
        self.assertEqual([r['id'] for r in seen], ['b', 'c'])
        self.assertEqual(seen[0]['actual'], 'Did X wrong in the report')
        self.assertEqual(seen[0]['original']['actual'], 'old')
        self.assertEqual(recs[1]['actual'], 'old')


def git(*args, cwd):
    subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True)


class WorktreeGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dev = Path(tmp.name) / 'Dev'
        self.repo = self.dev / 'Proj'
        self.repo.mkdir(parents=True)
        git('init', '-q', cwd=self.repo)
        git('-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-q', '--allow-empty', '-m', 'x', cwd=self.repo)
        import worktree_guard
        self.guard = worktree_guard

    def call(self, command, cwd=None, tool='Bash'):
        return self.guard.check({'tool_name': tool, 'tool_input': {'command': command}, 'cwd': str(cwd or self.repo)})

    def test_sibling_worktree_is_blocked(self):
        verdict = self.call('git worktree add ../proj-feature -b feature')
        self.assertEqual(verdict[0], 'block')
        self.assertIn('.worktrees/proj-feature', verdict[1])

    def test_inside_worktrees_is_clean(self):
        self.assertEqual(self.call('git worktree add .worktrees/feature -b feature')[0], 'clean')
        self.assertEqual(self.call('git -C "%s" worktree add "%s" -b f2' % (self.repo, self.repo / '.worktrees' / 'f2'),
                                   cwd=self.dev, tool='PowerShell')[0], 'clean')

    def test_cd_then_add_and_absolute_paths(self):
        verdict = self.call('cd %s && git worktree add %s' % (self.repo, self.dev / 'proj-x'), cwd=self.dev)
        self.assertEqual(verdict[0], 'block')
        self.assertEqual(self.call('cd %s; git worktree add --detach .worktrees/x HEAD' % self.repo, cwd=self.dev)[0], 'clean')

    def test_from_inside_a_worktree_resolves_main_repo(self):
        git('worktree', 'add', '-q', '.worktrees/a', '-b', 'a', cwd=self.repo)
        inner = self.repo / '.worktrees' / 'a'
        self.assertEqual(self.call('git worktree add ../../../sib -b b', cwd=inner)[0], 'block')  # beside Proj in Dev
        self.assertEqual(self.call('git worktree add ../b -b b', cwd=inner)[0], 'clean')  # Proj/.worktrees/b

    def test_variables_are_expanded_or_not_counted(self):
        repo = self.repo.as_posix()
        self.assertEqual(self.call('S=%s; git -C $S worktree add ../sib -b s' % repo, cwd=self.dev)[0], 'block')
        self.assertEqual(self.call('S=%s && git -C "$S" worktree add .worktrees/x -b x' % repo, cwd=self.dev)[0], 'clean')
        self.assertEqual(self.call('git -C $NOT_SET_ANYWHERE/Proj worktree add ../escape -b e')[0], 'unknown')
        self.assertEqual(self.call('git worktree add $(pwd)/../x -b x')[0], 'unknown')

    def test_code_and_heredocs_are_not_commands(self):
        heredoc = "python - <<'EOF'\nself.call('git worktree add ../sib -b s')\nEOF\necho done"
        self.assertIsNone(self.call(heredoc))
        self.assertIsNone(self.call("python -c \"x='S=1; git -C $S worktree add ../sib -b s' % y\""))
        self.assertEqual(self.call("cat <<EOF > f\nhello\nEOF\ngit worktree add ../sib2 -b s2")[0], 'block')

    def test_unrelated_commands_are_not_opportunities(self):
        self.assertIsNone(self.call('git worktree list'))
        self.assertIsNone(self.call('echo worktree add'))
        self.assertIsNone(self.guard.check({'tool_name': 'Read', 'tool_input': {'file_path': 'x'}}))

    def test_audit_finds_escapes(self):
        git('worktree', 'add', '-q', str(self.dev / 'proj-sib'), '-b', 's', cwd=self.repo)
        git('worktree', 'add', '-q', '.worktrees/ok', '-b', 'ok', cwd=self.repo)
        found = self.guard.audit(self.dev)
        self.assertEqual([Path(f['worktree']).name for f in found], ['proj-sib'])


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, RSIE_LEDGERS=str(self.root / 'ledgers'), RSIE_GUARD_STATE=str(self.root / 'state'),
                        RSIE_GUARD_CONFIG=str(self.root / 'no-config.json'),
                        RSIE_LOOKUP_PATTERN=r'mcp__notes__(?:search|query)|mcp__codex_apps__notes__search|tools\.mcp__notes__search|notes-search')

    def hook(self, payload):
        done = subprocess.run([sys.executable, '-I', str(ROOT / 'guards' / 'pretooluse.py')], input=json.dumps(payload),
                              capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else None

    def events(self):
        path = self.root / 'ledgers' / 'opportunities.jsonl'
        return [json.loads(l) for l in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def test_hook_denies_and_logs(self):
        repo = self.root / 'Dev' / 'P'
        repo.mkdir(parents=True)
        git('init', '-q', cwd=repo)
        answer = self.hook({'tool_name': 'Bash', 'tool_input': {'command': 'git worktree add ../p-x'}, 'cwd': str(repo),
                            'session_id': 's1'})
        self.assertEqual(answer['hookSpecificOutput']['permissionDecision'], 'deny')
        self.hook({'tool_name': 'Bash', 'tool_input': {'command': 'git worktree add .worktrees/p-x'}, 'cwd': str(repo),
                   'session_id': 's1'})
        self.assertEqual([(e['guard'], e['outcome']) for e in self.events()],
                         [('worktree-outside-project', 'block'), ('worktree-outside-project', 'clean')])

    def test_wrap_up_failure_report_is_refused_once(self):
        payload = {'tool_name': 'mcp__ccd_turn__wrap_up', 'session_id': 's2',
                   'tool_input': {'recap': 'Built the page. The export still fails on the second file.'}}
        self.assertEqual(self.hook(payload)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIsNone(self.hook(payload))
        self.assertIsNone(self.hook({'tool_name': 'mcp__ccd_turn__wrap_up', 'session_id': 's2',
                                     'tool_input': {'recap': 'Export works for both files; tests pass.'}}))
        self.assertEqual([e['outcome'] for e in self.events()], ['block', 'escaped', 'clean'])

    def test_lookup_first(self):
        bare = self.root / 'bare.jsonl'
        bare.write_text('{"type":"user"}\n', encoding='utf-8')
        looked = self.root / 'looked.jsonl'
        looked.write_text('{"type":"assistant","message":{"content":[{"type":"tool_use","name":"mcp__notes__search"}]}}\n', encoding='utf-8')
        edit = {'tool_name': 'Edit', 'tool_input': {}, 'session_id': 'a', 'transcript_path': str(bare)}
        self.assertEqual(self.hook(edit)['hookSpecificOutput']['permissionDecision'], 'deny')
        self.assertIsNone(self.hook(edit))  # once per session
        self.assertIsNone(self.hook(dict(edit, session_id='b', transcript_path=str(looked))))
        self.assertIsNone(self.hook(dict(edit, session_id='c', agent_id='sub')))  # subagents skipped
        self.assertEqual([e['outcome'] for e in self.events()], ['block', 'clean'])
        # A hook's instructions that only mention the lookup are not a lookup.
        mention = self.root / 'mention.jsonl'
        mention.write_text(json.dumps({'type': 'user', 'message': {'content': 'Search first: notes-search "q" or mcp__notes__search'}}) + '\n', encoding='utf-8')
        answer = self.hook(dict(edit, session_id='d', transcript_path=str(mention)))
        self.assertEqual(answer['hookSpecificOutput']['permissionDecision'], 'deny')

    def test_lookup_guard_is_off_until_configured(self):
        del self.env['RSIE_LOOKUP_PATTERN']
        bare = self.root / 'bare.jsonl'
        bare.write_text('{"type":"user"}\n', encoding='utf-8')
        self.assertIsNone(self.hook({'tool_name': 'Edit', 'tool_input': {}, 'session_id': 'a', 'transcript_path': str(bare)}))
        self.assertEqual(self.events(), [])

    def test_guards_can_be_switched_off(self):
        self.env['RSIE_GUARDS_OFF'] = '1'
        self.assertIsNone(self.hook({'tool_name': 'mcp__ccd_turn__wrap_up', 'session_id': 'z',
                                     'tool_input': {'recap': 'it failed'}}))


class ClosureTests(unittest.TestCase):
    FIX = {'guard': 'g', 'installed_at': '2026-12-01T00:00:00+00:00', 'close_after': 3, 'records': ['old'], 'topics': ['t']}

    def ev(self, hour, outcome):
        return {'guard': 'g', 'at': '2026-12-01T%02d:00:00+00:00' % hour, 'outcome': outcome}

    def test_closes_only_after_n_clean(self):
        recs = [{'id': 'old', 'topic': 't', 'occurred_at': '2026-11-07'}]
        s = closure.status(self.FIX, recs, [self.ev(1, 'clean'), self.ev(2, 'clean')])
        self.assertEqual(s['status'], 'guarded')
        s = closure.status(self.FIX, recs, [self.ev(1, 'clean'), self.ev(2, 'block'), self.ev(3, 'clean'), self.ev(4, 'clean')])
        self.assertEqual(s['status'], 'closed')
        self.assertEqual((s['opportunities'], s['mistakes'], s['mistakes_per_opportunity']), (4, 1, 0.25))

    def test_repeat_reopens_and_recloses(self):
        recs = [{'id': 'old', 'topic': 't', 'occurred_at': '2026-11-07'},
                {'id': 'new', 'topic': 't', 'occurred_ts': '2026-12-01T05:00:00+00:00'}]
        events = [self.ev(h, 'clean') for h in (1, 2, 3)]
        s = closure.status(self.FIX, recs, events)
        self.assertEqual((s['status'], s['repeats']), ('reopened', 1))
        s = closure.status(self.FIX, recs, events + [self.ev(h, 'clean') for h in (6, 7, 8)])
        self.assertEqual(s['status'], 'closed')
        self.assertEqual([c['status'] for c in s['changes']], ['closed', 'reopened', 'closed'])
        s = closure.status(self.FIX, recs[:1], events + [self.ev(4, 'escaped')])
        self.assertEqual(s['status'], 'reopened')

    def test_void_cancels_a_miscounted_event(self):
        recs = [{'id': 'old', 'topic': 't', 'occurred_at': '2026-11-07'}]
        events = [dict(self.ev(h, 'clean'), session_id='s') for h in (1, 2, 3)]
        events.append({'guard': 'g', 'outcome': 'void', 'voids_at': events[2]['at'], 'voids_session': 's'})
        s = closure.status(self.FIX, recs, events)
        self.assertEqual((s['status'], s['clean']), ('guarded', 2))

    def test_evaluate_logs_changes_once_and_overlays(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'opportunities.jsonl'
            path.write_text(''.join(json.dumps(self.ev(h, 'clean')) + '\n' for h in (1, 2, 3)), encoding='utf-8')
            recs = [{'id': 'old', 'topic': 't', 'occurred_at': '2026-11-07', 'status': 'open'}]
            fixes = closure.evaluate(tmp, recs, [self.FIX])
            closure.evaluate(tmp, recs, [self.FIX])
            log = (Path(tmp) / 'closure-log.jsonl').read_text(encoding='utf-8').splitlines()
            self.assertEqual(len(log), 1)
            self.assertEqual(closure.overlay(recs, fixes)[0]['status'], 'closed')
            self.assertEqual(recs[0]['status'], 'open')


class CodexAndSurfaceTests(HookTests):
    def hook_as(self, payload, agent):
        done = subprocess.run([sys.executable, '-I', str(ROOT / 'guards' / 'pretooluse.py'), '--agent', agent],
                              input=json.dumps(payload), capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout) if done.stdout.strip() else None

    def test_codex_shell_and_stop(self):
        repo = self.root / 'Dev' / 'P'
        repo.mkdir(parents=True)
        git('init', '-q', cwd=repo)
        answer = self.hook_as({'tool_name': 'exec_command', 'session_id': 'c1',
                               'tool_input': {'cmd': ['git', 'worktree', 'add', '../p-x'], 'workdir': str(repo)}}, 'codex')
        self.assertEqual(answer['hookSpecificOutput']['permissionDecision'], 'deny')
        stop = {'hook_event_name': 'Stop', 'session_id': 'c2', 'last_assistant_message': 'Done, but the export still fails.'}
        self.assertEqual(self.hook_as(stop, 'codex')['decision'], 'block')
        self.assertIsNone(self.hook_as(dict(stop, stop_hook_active=True), 'codex'))
        events = self.events()
        self.assertEqual([(e['agent'], e['outcome']) for e in events],
                         [('codex', 'block'), ('codex', 'block'), ('codex', 'escaped')])

    def test_claude_closing_message_at_stop(self):
        def transcript(name, text):
            path = self.root / name
            path.write_text(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': text}]}}) + '\n',
                            encoding='utf-8')
            return str(path)
        handback = transcript('a.jsonl', 'Shipped the guards.\n\n**Still open:**\n- Codex gets no guards yet.')
        fixed = transcript('b.jsonl', 'The first test run failed on a path bug; I fixed it and all 34 tests pass. '
                                      'Your “Still open” correction was recorded as a repeat.')
        stop = {'hook_event_name': 'Stop', 'session_id': 's9', 'transcript_path': handback}
        self.assertEqual(self.hook(stop)['decision'], 'block')
        self.assertIsNone(self.hook(dict(stop, stop_hook_active=True)))
        self.assertIsNone(self.hook(dict(stop, session_id='s10', transcript_path=fixed)))
        self.assertEqual([e['outcome'] for e in self.events()], ['block', 'escaped', 'clean'])

    def test_codex_lookup_names(self):
        looked = self.root / 'codex.jsonl'
        looked.write_text('{"type":"response_item","payload":{"type":"custom_tool_call","name":"exec","input":"tools.mcp__notes__search({})"}}\n', encoding='utf-8')
        self.assertIsNone(self.hook_as({'tool_name': 'apply_patch', 'session_id': 'c3', 'tool_input': {},
                                        'transcript_path': str(looked)}, 'codex'))
        self.assertEqual(self.events()[-1]['outcome'], 'clean')


class SurfaceIntakeTests(unittest.TestCase):
    def test_reads_owner_turns_and_skips_program_sessions(self):
        import sqlite3
        import surface_intake
        with tempfile.TemporaryDirectory() as tmp:
            human, robot = Path(tmp) / 'human.jsonl', Path(tmp) / 'robot.jsonl'
            def rows(source):
                meta = {'type': 'session_meta', 'payload': {'id': 's', 'source': source}}
                ask = {'type': 'response_item', 'timestamp': '2026-12-01T10:00:00Z',
                       'payload': {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'I put the folder in ~/dev/x.'}]}}
                fix = {'type': 'response_item', 'timestamp': '2026-12-01T10:01:00Z',
                       'payload': {'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': 'why did you put it in ~/dev again, I told you it goes inside the project'}]}}
                return [json.dumps(r) + '\n' for r in (meta, ask, fix)]
            for path, source in ((human, 'vscode'), (robot, 'exec')):
                path.write_text(''.join(rows(source)), encoding='utf-8')
            db_path = Path(tmp) / 'capture.sqlite'
            db = sqlite3.connect(db_path)
            db.execute('CREATE TABLE turns (agent, session, source, locator, role, at, digest, cue)')
            for path, session in ((human, 'h'), (robot, 'r')):
                lines = path.read_bytes().split(b'\n')
                offsets = [sum(len(l) + 1 for l in lines[:i]) for i in range(3)]
                db.execute('INSERT INTO turns VALUES (?,?,?,?,?,?,?,?)', ('codex', session, str(path), str(offsets[1]), 'assistant', '2026-12-01T10:00:00Z', '', None))
                db.execute('INSERT INTO turns VALUES (?,?,?,?,?,?,?,?)', ('codex', session, str(path), str(offsets[2]), 'user', '2026-12-01T10:01:00Z', '', None))
            db.commit()
            db.close()
            found, rejected, coverage = surface_intake.capture_candidates(db_path, 3, today=__import__('datetime').date(2026, 12, 1))
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]['agent'], 'codex')
            self.assertIn('~/dev/x', found[0]['agent_before'])
            self.assertEqual(coverage['codex']['automated_skipped'], 1)
            rec = ci.records_from(found[0], {'verdict': 'real', 'actual': 'Put the new folder directly in ~/dev again.',
                                             'expected': 'Create the folder inside the project folder as the owner said.'})
            self.assertEqual((rec[0]['agent_id'], rec[0]['surface']), ('codex', 'codex'))

    def test_budget_stops_judge_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'cost.jsonl'
            log.write_text(json.dumps({'at': __import__('datetime').datetime.now().isoformat(), 'tokens': 5000}) + '\n', encoding='utf-8')
            self.assertEqual(ci.spent_today(log), 5000)
            self.assertEqual(ci.codex_judge([{'id': 'x', 'owner_turn': 't'}], cost_log=log, daily_tokens=1000), {})


class InstallTests(unittest.TestCase):
    def test_install_keeps_trusted_positions_and_is_idempotent(self):
        import install
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            release = tmp / 'rel'
            (release / 'guards').mkdir(parents=True)
            (release / 'guards' / 'pretooluse.py').write_text('', encoding='utf-8')
            codex = tmp / 'hooks.json'
            trusted = {'matcher': 'x', 'hooks': [{'type': 'command', 'command': 'curated_memory_hook.py'}]}
            codex.write_text(json.dumps({'hooks': {'PreToolUse': [trusted], 'Stop': [{'hooks': [{'command': 'capture'}]}]}}), encoding='utf-8')
            claude = tmp / 'settings.json'
            claude.write_text(json.dumps({'hooks': {'Stop': [{'hooks': [{'command': 'capture'}]}]}}), encoding='utf-8')
            launcher = install.write_launcher(tmp / 'rsie')
            self.assertEqual(install.write_launcher(tmp / 'rsie').read_text(encoding='utf-8'), install.LAUNCHER)
            for _ in range(2):
                install.install_codex(codex, launcher, 'py')
                install.install_claude(claude, launcher, 'py')
            c = json.loads(codex.read_text(encoding='utf-8'))['hooks']
            self.assertEqual(c['PreToolUse'][0], trusted)
            self.assertEqual(len(c['PreToolUse']), 2)
            self.assertIn('--agent codex', c['Stop'][1]['hooks'][0]['command'])
            s = json.loads(claude.read_text(encoding='utf-8'))['hooks']
            self.assertEqual((len(s['PreToolUse']), len(s['Stop'])), (1, 2))
            self.assertIn('guard-hook.py', s['Stop'][1]['hooks'][0]['command'])
            compile(install.LAUNCHER, 'guard-hook.py', 'exec')

    def test_stamp_installed_starts_counts_once(self):
        import install
        with tempfile.TemporaryDirectory() as tmp:
            reg = Path(tmp) / 'registry.json'
            reg.write_text(json.dumps({'fixes': [{'guard': 'a', 'installed_at': None},
                                                 {'guard': 'b', 'installed_at': '2026-01-01T00:00:00+00:00'}]}), encoding='utf-8')
            install.stamp_installed(reg, now='2026-12-02T00:00:00+00:00')
            install.stamp_installed(reg, now='2027-01-01T00:00:00+00:00')
            fixes = json.loads(reg.read_text(encoding='utf-8'))['fixes']
            self.assertEqual([f['installed_at'] for f in fixes], ['2026-12-02T00:00:00+00:00', '2026-01-01T00:00:00+00:00'])

    def test_shipped_registry_is_not_installed(self):
        fixes = closure.load_registry()
        self.assertTrue(fixes)
        self.assertTrue(all(not f.get('installed_at') for f in fixes))


class ImproverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        os.environ['RSIE_IMPROVER_HOME'] = str(Path(tmp.name) / 'judge')
        self.addCleanup(os.environ.pop, 'RSIE_IMPROVER_HOME', None)
        import importlib
        import improver
        self.improver = importlib.reload(improver)

    def test_seeded_registry_and_active_version(self):
        self.assertTrue((Path(os.environ['RSIE_IMPROVER_HOME']) / 'registry.json').is_file())
        kw = self.improver.judge_kwargs()
        self.assertEqual(set(kw), {'model', 'effort', 'brief'})
        self.assertTrue(self.improver.valid_template(kw['brief']))

    def test_promotion_rule(self):
        base = {'f1': 0.80, 'tokens': 100000, 'graded': 10, 'n': 10}
        decide = self.improver.decide
        self.assertTrue(decide(base, dict(base, f1=0.83))[0])
        self.assertTrue(decide(base, dict(base, f1=0.795, tokens=70000))[0])
        self.assertFalse(decide(base, dict(base, f1=0.81, tokens=95000))[0])
        self.assertFalse(decide(base, dict(base, f1=0.90, graded=9))[0])

    def test_invalid_proposals_are_refused(self):
        self.assertFalse(self.improver.valid_template('Grade {keys} {reasons} but no topics. Turns:'))
        self.assertFalse(self.improver.valid_template('{keys} {reasons} {known} {"id": 1}\nTurns:'))


if __name__ == '__main__':
    unittest.main()
