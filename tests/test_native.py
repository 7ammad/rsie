import importlib
import hashlib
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


class NativeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / 'project with spaces'
        self.project.mkdir()
        onboard.onboard(self.root / 'agents', 'fixture-agent', ROOT / 'examples/methods.json', 'codex')
        self.config = self.root / 'agents/fixture-agent/config.json'

    def test_claude_frontloaded_bash_capture_preserves_current_receipt(self):
        native = importlib.import_module('native')
        import shlex
        onboard.onboard(self.root / 'agents', 'claude-agent', ROOT / 'examples/methods.json', 'claude')
        config = self.root / 'agents/claude-agent/config.json'
        manifest = native.enroll(self.project, config, 'claude', 'fixture-project')
        event = {'hook_event_name': 'SessionStart', 'session_id': 'claude-session', 'cwd': str(self.project)}
        start = native.handle(manifest, event)['hookSpecificOutput']['additionalContext']
        self.assertTrue(start.startswith('MANDATORY BEFORE FIRST FINAL RESPONSE'))
        self.assertIn('commands and result template arrive with UserPromptSubmit', start)
        self.assertNotIn('current result template is included below', start)
        event.update(hook_event_name='UserPromptSubmit', prompt='Read the fixture source')
        initial = native.handle(manifest, event)['hookSpecificOutput']['additionalContext']
        self.assertTrue(initial.startswith('MANDATORY BEFORE FIRST FINAL RESPONSE'))
        commands = json.loads(initial.split('Claude Bash commands (one operation per tool call): ', 1)[1].split('\n', 1)[0])
        argv = json.loads(initial.split('Resolved executable argv (replace only angle-bracket data placeholders): ', 1)[1].split('\n', 1)[0])
        for name in ('task_read', 'refresh', 'finalize'):
            self.assertEqual(shlex.split(commands[name]), [x.replace('\\', '/') for x in argv[name]])
            self.assertNotIn('\\', commands[name])
            self.assertNotIn('&&', commands[name])
            self.assertNotIn('cd ', commands[name])
        self.assertLess(initial.index('Claude Bash commands'), initial.index('RSIE exact current accepted methods'))
        self.assertIn('Do not combine commands', initial)
        self.assertIn('No schema search is needed', initial)
        self.assertIn('Signal object contract:', initial)
        self.assertIn('[A-Za-z0-9][A-Za-z0-9._-]{0,95}', initial)
        self.assertIn('observation_id', initial)
        self.assertIn('source_sha256', initial)
        turn = native.status(manifest)['sessions']['claude-session']['current']
        source = self.project / 'source.txt'
        source.write_text('fixture source checked')
        core.run(config, ['task-read', turn['task_id'], '--path', str(source), '--note', 'actual source read'])
        old_delivery = turn['delivery_path']
        refreshed = native.refresh(manifest, 'claude-session')['hookSpecificOutput']['additionalContext']
        self.assertTrue(refreshed.startswith('MANDATORY BEFORE FIRST FINAL RESPONSE'))
        turn = native.status(manifest)['sessions']['claude-session']['current']
        self.assertNotEqual(turn['delivery_path'], old_delivery)
        delivery = json.loads(Path(turn['delivery_path']).read_text())
        template = json.loads(refreshed.split('Current result template (null fields REQUIRE actual observations; not valid until filled): ', 1)[1].split('\n', 1)[0])
        self.assertEqual(template['delivery_sha256'], delivery['receipt_sha256'])
        self.assertIsNone(template['corrections'])
        self.assertIsNone(template['reminders'])
        self.assertIn('Prospective count definitions:', refreshed)
        self.assertEqual(template['method_versions'], {k: {'id': v['id'], 'sha256': v['sha256']} for k, v in delivery['methods'].items()})
        template.update(method_step='Read actual fixture source', visible_output='fixture source checked', source_available=True,
                        source_before_judgment='success', corrections=1, reminders=0, experience_disposition='success',
                        signals=[{'id': 'fixture-source-success', 'kind': 'success', 'diagnosis': 'unknown',
                                  'observation': 'Read fixture source and matched expected content', 'attribution': 'fixture test source read'}], task_success=True)
        Path(turn['result_path']).write_text(json.dumps(template))
        # Routine delivery/read/refresh did not prompt an omitted step. This
        # actual Stop refusal does: one validator correction and one reminder.
        stop = {**event, 'hook_event_name': 'Stop', 'stop_hook_active': False}
        refusal = native.handle(manifest, stop)
        self.assertEqual(refusal['decision'], 'block')
        error = native.status(manifest)['sessions']['claude-session']['current']['error']
        self.assertEqual(error, 'Corrections must equal linked signals')
        self.assertEqual(core.run(config, ['inspect']).get('observations', {}), {})
        template.update(reminders=1, signals=[
            {'id': 'fixture-validator-correction', 'kind': 'correction', 'diagnosis': 'unknown',
             'observation': error, 'attribution': 'Native Stop validator rejected this result and requested repair'},
            {'id': 'fixture-validation-friction', 'kind': 'friction', 'diagnosis': 'unknown',
             'observation': 'Repaired the validator-rejected correction accounting before finalize',
             'attribution': 'Fixture observed Stop refusal and repair'}])
        Path(turn['result_path']).write_text(json.dumps(template))
        events_before = len(native.status(manifest)['events'])
        self.assertEqual(native.finalize(manifest, 'claude-session')['disposition'], 'captured')
        turn = native.status(manifest)['sessions']['claude-session']['current']
        self.assertEqual(turn['capture_origin'], 'agent-command')
        self.assertEqual(turn['stop_attempts'], 1)
        self.assertEqual(len(native.status(manifest)['events']), events_before)
        self.assertEqual(core.run(config, ['task-show', turn['task_id']])['task']['status'], 'completed')
        state = core.run(config, ['inspect'])
        observation = state['observations'][template['observation_id']]
        self.assertEqual((observation['corrections'], observation['reminders']), (1, 1))
        signal = state['signals']['fixture-validator-correction']
        self.assertEqual(signal['kind'], 'correction')
        self.assertEqual(signal['observation'], error)
        self.assertEqual(signal['source']['path'], str(Path(turn['result_path']).resolve()))
        self.assertEqual(signal['source']['sha256'], hashlib.sha256(Path(turn['result_path']).read_bytes()).hexdigest())
        self.assertEqual(state['signals']['fixture-validation-friction']['kind'], 'friction')
        self.assertEqual(native.handle(manifest, stop), {})

    def test_enroll_merge_uninstall_preserves_unrelated_edits_and_identity(self):
        native = importlib.import_module('native')
        settings = self.project / '.codex/hooks.json'
        settings.parent.mkdir()
        unrelated = {'matcher': 'startup', 'hooks': [{'type': 'command', 'command': 'existing-hook'}]}
        settings.write_text(json.dumps({'hooks': {'SessionStart': [unrelated]}, 'other': 'preserved'}))
        manifest = native.enroll(self.project, self.config, 'codex', 'fixture-project')
        merged = json.loads(settings.read_text())
        self.assertEqual(merged['hooks']['SessionStart'][0], unrelated)
        self.assertEqual(set(merged['hooks']), {'SessionStart', 'UserPromptSubmit', 'Stop'})
        merged['later-user-edit'] = True
        settings.write_text(json.dumps(merged))
        native.uninstall(manifest)
        restored = json.loads(settings.read_text())
        self.assertEqual(restored['hooks'], {'SessionStart': [unrelated]})
        self.assertTrue(restored['later-user-edit'])
        self.assertEqual(restored['other'], 'preserved')

    def test_context_refresh_stop_missingness_and_reentry_are_persisted(self):
        native = importlib.import_module('native')
        manifest = native.enroll(self.project, self.config, 'codex', 'fixture-project')
        event = {'hook_event_name': 'SessionStart', 'session_id': 'session-1', 'cwd': str(self.project), 'source': 'compact'}
        start = native.handle(manifest, event)
        self.assertIn('working-v1', start['hookSpecificOutput']['additionalContext'])
        event.update(hook_event_name='UserPromptSubmit', prompt='fixture ordinary prompt', turn_id='turn-1')
        delivered = native.handle(manifest, event)
        self.assertEqual(native.handle(manifest, event), delivered)
        stop = {'hook_event_name': 'Stop', 'session_id': 'session-1', 'cwd': str(self.project), 'turn_id': 'turn-1', 'stop_hook_active': False}
        self.assertEqual(native.handle(manifest, stop)['decision'], 'block')
        stop['stop_hook_active'] = True
        self.assertEqual(native.handle(manifest, stop), {})
        report = native.status(manifest)
        turn = report['sessions']['session-1']['current']
        self.assertEqual(turn['disposition'], 'unresolved')
        self.assertEqual(turn['surface'], 'unknown')
        self.assertIsNone(turn['metrics'])
        task = core.run(self.config, ['task-show', turn['task_id']])
        self.assertEqual(task['task']['status'], 'canceled')
        self.assertEqual(core.run(self.config, ['inspect']).get('observations', {}), {})
        before = (self.config.parent / 'state.json').read_bytes()
        event['cwd'] = str(self.root)
        with self.assertRaisesRegex(core.WorkflowError, 'unenrolled'):
            native.handle(manifest, event)
        self.assertEqual((self.config.parent / 'state.json').read_bytes(), before)

    def test_enrollment_review_refuses_project_path_escape_and_manifest_redirect(self):
        native = importlib.import_module('native')
        onboard.onboard(self.root / 'agents', 'claude-agent', ROOT / 'examples/methods.json', 'claude')
        for directory, host_id in (('.codex', 'codex'), ('.claude', 'claude'), ('.rsie-native', 'codex')):
            project = self.root / ('boundary-' + directory[1:])
            project.mkdir()
            outside = self.root / ('outside-' + directory[1:])
            outside.mkdir()
            preserved = outside / 'preserved.json'
            preserved.write_text('{"outside":true}')
            link = project / directory
            if os.name == 'nt':
                command = "New-Item -ItemType Junction -Path '" + str(link).replace("'", "''") + "' -Target '" + str(outside).replace("'", "''") + "' | Out-Null"
                subprocess.run(['powershell', '-NoProfile', '-Command', command], check=True, capture_output=True)
            else:
                link.symlink_to(outside, target_is_directory=True)
            self.addCleanup(link.rmdir if os.name == 'nt' else link.unlink)
            config = self.config if host_id == 'codex' else self.root / 'agents/claude-agent/config.json'
            before = {p.name: p.read_bytes() for p in outside.iterdir()}
            with self.assertRaisesRegex(core.WorkflowError, 'escapes enrolled project'):
                native.enroll(project, config, host_id, 'fixture-project')
            self.assertEqual({p.name: p.read_bytes() for p in outside.iterdir()}, before)
        manifest_path = native.enroll(self.project, self.config, 'codex', 'fixture-project')
        manifest = json.loads(Path(manifest_path).read_text())
        unrelated = self.root / 'unrelated-settings.json'
        unrelated.write_text('{"unrelated":true}')
        manifest['settings'] = str(unrelated)
        Path(manifest_path).write_text(json.dumps(manifest))
        with self.assertRaisesRegex(core.WorkflowError, 'settings path'):
            native.uninstall(manifest_path)
        self.assertEqual(unrelated.read_text(), '{"unrelated":true}')
        self.assertTrue(Path(manifest_path).exists())

    def test_enrollment_review_uninstall_after_user_removed_hooks_section(self):
        native = importlib.import_module('native')
        manifest = native.enroll(self.project, self.config, 'codex', 'fixture-project')
        settings = self.project / '.codex/hooks.json'
        settings.write_text('{"later-user-edit":true}')
        native.uninstall(manifest)
        self.assertEqual(json.loads(settings.read_text()), {'later-user-edit': True})
        self.assertFalse(Path(manifest).exists())

    @unittest.skipUnless(os.name == 'nt', 'Windows ACL inheritance regression')
    def test_windows_native_workspace_and_atomic_writes_inherit_parent_acl(self):
        native = importlib.import_module('native')
        namespace = self.project / 'agents'
        # TemporaryDirectory itself is private; grant only this fixture's current
        # user an inheritable read ACE to model an already-authorized project ACL.
        command = "Import-Module ($PSHOME + '/Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1'); $path = '" + str(self.project).replace("'", "''") + "'; $acl = Get-Acl -LiteralPath $path; $sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User; $rule = [System.Security.AccessControl.FileSystemAccessRule]::new($sid, 'ReadAndExecute', 'ContainerInherit,ObjectInherit', 'None', 'Allow'); $acl.AddAccessRule($rule); Set-Acl -LiteralPath $path -AclObject $acl"
        configured = subprocess.run(['powershell', '-NoProfile', '-Command', command], capture_output=True, text=True, timeout=20)
        self.assertEqual(configured.returncode, 0, configured.stderr)
        onboard.onboard(namespace, 'sandbox-agent', ROOT / 'examples/methods.json', 'codex')
        config = namespace / 'sandbox-agent/config.json'
        manifest = native.enroll(self.project, config, 'codex', 'fixture-project')
        core.run(config, ['freeze', '--authority', 'fixture', '--note', 'ACL-preserving atomic state replacement'])
        native.handle(manifest, {'hook_event_name': 'SessionStart', 'session_id': 'acl-fixture', 'cwd': str(self.project)})
        paths = [config.parent, config, config.parent / 'state.json', Path(manifest), self.project / '.codex/hooks.json']
        for path in paths:
            command = "Import-Module ($PSHOME + '/Modules/Microsoft.PowerShell.Security/Microsoft.PowerShell.Security.psd1'); $acl = Get-Acl -LiteralPath '" + str(path).replace("'", "''") + "'; [pscustomobject]@{protected=$acl.AreAccessRulesProtected; inherited=@($acl.Access | Where-Object IsInherited).Count} | ConvertTo-Json -Compress"
            result = subprocess.run(['powershell', '-NoProfile', '-Command', command], check=True, capture_output=True, text=True, timeout=20)
            acl = json.loads(result.stdout)
            self.assertFalse(acl['protected'], str(path))
            self.assertGreater(acl['inherited'], 0, str(path))
        native.handle(manifest, {'hook_event_name': 'UserPromptSubmit', 'session_id': 'acl-fixture',
                                'cwd': str(self.project), 'prompt': 'fixture accounting timing probe'})
        command = json.loads(Path(manifest).read_text())['owned_entries']['Stop']['hooks'][0]['commandWindows']
        stopped = subprocess.run(['powershell', '-NoProfile', '-Command', command],
            input=json.dumps({'hook_event_name': 'Stop', 'session_id': 'acl-fixture', 'cwd': str(self.project), 'stop_hook_active': False}),
            capture_output=True, text=True, timeout=10)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(json.loads(stopped.stdout)['decision'], 'block')
        self.assertEqual(native.status(manifest)['sessions']['acl-fixture']['current']['stop_attempts'], 1)

    def test_prospective_text_task_automatically_captures_actual_result_after_source_read(self):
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
        source = self.project / 'source.txt'
        source.write_text('fixture source checked')
        core.run(self.config, ['task-read', 'ordinary-1', '--path', str(source), '--note', 'actual source read'])
        native.refresh(manifest, 'session')
        turn = native.status(manifest)['sessions']['session']['current']
        delivery = json.loads(Path(turn['delivery_path']).read_text())
        refreshed_context = turn['context_output']['hookSpecificOutput']['additionalContext']
        self.assertIn(delivery['receipt_sha256'], refreshed_context)
        self.assertIn('"corrections": null', refreshed_context)
        self.assertNotIn('"prompt_event":', refreshed_context)
        result = {'delivery_sha256': delivery['receipt_sha256'], 'agent_id': 'fixture-agent', 'host': 'codex', 'surface': 'text',
            'task_id': 'ordinary-1', 'project': 'fixture-project', 'observation_id': 'native-observed-1',
            'method_versions': {k: {'id': v['id'], 'sha256': v['sha256']} for k, v in delivery['methods'].items()},
            'phase': 'baseline', 'protocol_id': protocol['id'], 'protocol_sha256': protocol['sha256'],
            'source_artifact': str(source), 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
            'method_step': 'Read fixture source', 'visible_output': 'fixture source checked', 'source_available': True,
            'source_before_judgment': 'success', 'corrections': 0, 'reminders': 0, 'experience_disposition': 'no-signal',
            'signals': [], 'task_success': True}
        stop = {'hook_event_name': 'Stop', 'session_id': 'session', 'cwd': str(self.project), 'turn_id': 'turn', 'stop_hook_active': False}
        Path(turn['result_path']).write_text(json.dumps({**result, 'corrections': 1}))
        refusal = native.handle(manifest, stop)
        self.assertEqual(refusal['decision'], 'block')
        self.assertIn('"finalize":', refusal['reason'])
        self.assertEqual(core.run(self.config, ['inspect']).get('observations', {}), {})
        Path(turn['result_path']).write_text(json.dumps(result))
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

    def test_hook_cli_json_and_claude_enrollment_and_lock_failure(self):
        native = importlib.import_module('native')
        onboard.onboard(self.root / 'agents', 'claude-agent', ROOT / 'examples/methods.json', 'claude')
        config = self.root / 'agents/claude-agent/config.json'
        manifest = native.enroll(self.project, config, 'claude', 'fixture-project')
        payload = {'hook_event_name': 'SessionStart', 'session_id': 'claude-session', 'cwd': str(self.project), 'source': 'compact'}
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'native.py'), 'handle', '--manifest', manifest],
            input=json.dumps(payload), capture_output=True, text=True, cwd=self.root, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['hookSpecificOutput']['hookEventName'], 'SessionStart')
        settings = json.loads((self.project / '.claude/settings.local.json').read_text())
        self.assertEqual(settings['hooks']['Stop'][0]['hooks'][0]['timeout'], 30)
        (config.parent / '.native-hook-lock').mkdir()
        before = (config.parent / 'state.json').read_bytes()
        with self.assertRaisesRegex(core.WorkflowError, 'already active'):
            native.handle(manifest, payload)
        self.assertEqual((config.parent / 'state.json').read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
