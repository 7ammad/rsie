"""Tool/harness lifecycle through the public CLI and host seams, in temp workspaces."""
import contextlib
import copy
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cli
import host
import experience
import mistake_pipeline
import rsie_core as core


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / 'config.json'
        engine = Path(__file__).resolve().parents[1]
        shutil.copyfile(engine / 'examples/methods.json', self.root / 'methods.json')
        self.write('config.json', dict(agent_id='artifact-fixture', state_path='state.json', evidence_dir='evidence',
            methods_path='methods.json', artifact_locations={'native-context': 'applied'}))
        self.baseline = self.manifest('harness-v1', {'main.py': 'baseline main\n', 'helper.py': 'baseline helper\n'})
        self.restore(self.baseline)
        self.call('init')

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf8')
        return path

    def call(self, *args, error=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(['--config', str(self.config), *args])
        result = json.loads(output.getvalue())
        if error is not None:
            self.assertEqual(code, 1, result)
            self.assertIn(error, result['error'])
            return result
        self.assertEqual(code, 0, result)
        return result['result']

    def manifest(self, identity, files):
        entries = []
        for name, body in files.items():
            path = self.write('snapshots/' + identity + '/' + name, body)
            entries.append(dict(relative_path=name, snapshot_path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()))
        return dict(id=identity, name='native-context', kind='harness', files=entries)

    def restore(self, manifest):
        destination = self.root / 'applied'
        destination.mkdir(exist_ok=True)
        for entry in manifest['files']:
            shutil.copyfile(entry['snapshot_path'], destination / entry['relative_path'])

    def freeze(self):
        spec = dict(id='artifact-protocol', version=1, task_family='source-review', eligible_hosts=['codex'],
            eligible_surfaces=['text'], authority='isolated fixture', budget='same isolated tools and budget',
            metric_definitions={k: 'actual observations or unknown' for k in ['source_compliance', 'task_success',
                'corrections', 'reminders', 'wall_minutes', 'review_minutes', 'usage']},
            artifacts={'native-context': self.baseline})
        return self.call('protocol-freeze', '--file', str(self.write('protocol.json', spec)))

    def captured_task(self, tid, phase='baseline', proposal=None, before_capture=None, complete=True):
        binding = dict(protocol_id=self.protocol['id'], protocol_sha256=self.protocol['sha256'], purpose='ordinary-work',
            work_type='source-review', host='codex', surface='text', phase=phase)
        if proposal:
            binding['proposal'] = proposal
        task = dict(id=tid, owner='fixture', outcome='source review', acceptance='source checked', resume_action='return',
            next_action='review', environment='local', route='manual', authority='fixture', register_ref='project',
            constraints=['read source'], remaining=['capture'], measurement=binding)
        self.call('task-create', '--file', str(self.write(tid + '.task.json', task)))
        self.call('task-brief', tid)
        self.call('task-start', tid)
        evidence = self.write(tid + '.use.txt', 'Observed fixture harness invocation for ' + tid)
        artifact = self.call('activation')['artifacts']['native-context']
        self.call('task-artifact-use', tid, '--file', str(self.write(tid + '.use.json',
            dict(name='native-context', id=artifact['id'], sha256=artifact['sha256'], evidence=str(evidence),
                 use_step='Operator observed fixture harness run for this task'))))
        delivery = host.deliver(self.config, 'codex', tid, 'project', 'evidence/' + tid + '.delivery.json')
        source = self.write(tid + '.source.txt', 'source checked')
        result = dict(delivery_sha256=delivery['receipt_sha256'], agent_id='artifact-fixture', host='codex', surface='text',
            task_id=tid, project='project', observation_id=tid, phase=phase, protocol_id=self.protocol['id'],
            protocol_sha256=self.protocol['sha256'], method_versions={k:dict(id=v['id'],sha256=v['sha256']) for k,v in delivery['methods'].items()},
            artifact_versions={k:dict(id=v['id'],sha256=v['sha256']) for k,v in delivery['artifacts'].items()},
            artifact_use=delivery['task']['artifact_use'], source_artifact=str(source), source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            source_available=True, source_before_judgment='success', corrections=0, reminders=0, method_step='Read source',
            visible_output='source checked', wall_minutes=2 if phase == 'baseline' else 1,
            task_success=True, experience_disposition='success', signals=[])
        if proposal:
            result['proposal'] = proposal
        if before_capture:
            before_capture(result)
        captured = host.capture(self.config, 'evidence/' + tid + '.delivery.json', self.write(tid + '.result.json', result))
        if complete:
            self.call('task-complete', tid, '--note', 'Source and actual artifact use checked')
        return captured

    def prepared_candidate(self):
        self.protocol = self.freeze()
        for i in range(3):
            captured = self.captured_task('baseline-' + str(i))
            self.assertEqual(captured['observation']['artifacts'], self.protocol['artifacts'])
        incident = self.write('incident.jsonl', json.dumps(dict(id='incident-code', agent_id='codex',
            recurrence_key='performance', correction='Reduce measured harness overhead', status='active')) + '\n')
        def pipeline(*args):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = mistake_pipeline.main(['--config', str(self.config), *args])
            self.assertEqual(code, 0, output.getvalue())
            return json.loads(output.getvalue())['result']
        pipeline('import', '--source', str(incident))
        backlog = pipeline('list')
        group = backlog['rules'][0]['id']
        self.incident_record_id = backlog['records'][0]['id']
        pipeline('triage', group, '--disposition', 'candidate', '--diagnosis', 'measured-performance',
            '--action', 'Test a harness artifact', '--acceptance-check', 'Overhead removed', '--reason', 'Measured fixture overhead')
        pipeline('export', group, '--output', str(self.root / 'action.json'))
        source = self.write('episode.txt', 'Measured fixture overhead')
        episode = dict(id='artifact-episode', outcome='Reduce overhead', experience_kind='friction', observation='Measured fixture overhead',
            hypothesis='Artifact improves overhead', authority='fixture', owner='proposer', budget=self.protocol['budget'], stop='one cycle',
            sources=[dict(path=str(source),anchor='Measured fixture overhead',purpose='Observed overhead')],
            checks=[dict(question='Overhead removed?',evidence_kind='mechanical',acceptance='Overhead removed')],
            alternatives=[dict(id='keep-current',applicability='all work',tradeoff='overhead remains')])
        packet = experience.packet(self.config, self.write('episode.json', episode))['packet']
        self.candidate = self.manifest('harness-v2', {'main.py':'candidate main\n', 'helper.py':'candidate helper\n'})
        proposal = dict(id='artifact-proposal',target='artifact',surface='harness',agenda='Test overhead',authority='fixture',
            rationale='Observed overhead',expected_benefit='Less overhead',cost='bounded fixture',feedback='compare',
            limitation='Not actual production or approval',proposer='proposer',alternatives=['keep baseline'],candidate=self.candidate,
            lineage=dict(protocol_id=self.protocol['id'],protocol_sha256=self.protocol['sha256'],experience_packet=packet,
                action_export=str(self.root/'action.json'),signal_ids=[],observation_ids=[],diagnosis='measured-performance',
                intervention='performance-change',prediction=dict(defect='overhead',metric='wall_minutes',direction='lower',expected='less overhead',case_ids=['d0']),
                acceptance_checks=['Overhead removed'],budget=self.protocol['budget'],
                rollback={k:self.protocol['artifacts']['native-context'][k] for k in ['id','sha256']}))
        return self.call('propose','--file',str(self.write('proposal.json',proposal)))

    def test_freeze_pins_exact_multifile_baseline_and_location_without_changing_methods(self):
        before = self.call('activation')['accepted']
        protocol = self.freeze()
        self.assertEqual(protocol['artifacts']['native-context']['manifest']['location'], str(self.root / 'applied'))
        self.assertEqual(len(protocol['artifacts']['native-context']['manifest']['files']), 2)
        active = self.call('activation')
        self.assertEqual(active['accepted'], before)
        self.assertEqual(active['artifacts']['native-context']['id'], 'harness-v1')

    def test_source_linked_artifact_candidate_keeps_methods_and_baseline_artifact_selected(self):
        before = self.call('activation')['accepted']
        proposal = self.prepared_candidate()
        self.assertEqual(proposal['target'], 'artifact')
        self.assertEqual(proposal['qualification'], 'traced-protocol-v1')
        self.assertEqual(proposal['lineage']['record_ids'], [self.incident_record_id])
        self.assertEqual(proposal['lineage']['diagnosis'], 'measured-performance')
        self.assertEqual(self.call('activation')['accepted'], before)
        self.assertEqual(self.call('activation')['artifacts']['native-context']['id'], 'harness-v1')

    def evaluated_candidate(self):
        proposal = self.prepared_candidate()
        methods = {k:{'id':v['id'],'sha256':v['sha256']} for k,v in self.protocol['methods'].items()}
        candidate_record = dict(id=proposal['candidate']['id'],sha256=core.digest(proposal['candidate']),manifest=proposal['candidate'])
        comparison = dict(proposal=proposal['id'],candidate_sha256=candidate_record['sha256'],based_on=proposal['based_on'],
            protocol_id=self.protocol['id'],protocol_sha256=self.protocol['sha256'],improver=proposal['lineage']['supplied_improver'],
            reviewer='reviewer',hard_blockers=[],budget_met=True,cases=[])
        for i,cid in enumerate(['d0','d1','d2','held']):
            input_path = self.write(cid+'.input.txt', 'separate case '+cid)
            case = dict(id=cid,role='development' if i<3 else 'held-back',defect='overhead',evidence='fixture report',
                budget=self.protocol['budget'],tools=['isolated fixture'],current='fail' if i==0 else 'pass',candidate='pass',
                input=self.receipt(input_path))
            for side,artifacts,outcome in [('baseline',self.protocol['artifacts'],case['current']),('candidate',{'native-context':candidate_record},'pass')]:
                output = self.write(cid+'.'+side+'.output.txt', 'observed fixture output')
                report = dict(case_id=cid,input_sha256=case['input']['sha256'],methods=methods,artifacts=artifacts,
                    tools=case['tools'],budget=case['budget'],budget_met=True,outcome=outcome,hard_failures=[],output=self.receipt(output))
                case[side+'_artifact']=self.receipt(self.write(cid+'.'+side+'.report.json',report))
            comparison['cases'].append(case)
        self.comparison = self.write('comparison.json',comparison)
        evaluated = self.call('proposal-evaluate',proposal['id'],'--file',str(self.comparison))
        self.assertEqual(evaluated['decision'],'accepted')
        return proposal

    def receipt(self,path):
        return dict(path=str(path),sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    def application_decision(self,proposal):
        sha=core.digest(proposal['candidate'])
        approval=self.write('approval.txt','Operator approved '+proposal['id']+' '+sha)
        applied=self.write('application.txt','Operator applied '+proposal['id']+' '+sha+' at '+str(self.root/'applied'))
        return self.write('decision.json',dict(authority='fixture authorization',actor='fixture owner',scope='external-artifact',
            rationale='tested exact artifact',reviewer='reviewer',comparison=str(self.comparison),
            approval=dict(by='Operator',reference='fixture approval event',path=str(approval)),application=self.receipt(applied)))

    def test_approved_external_application_postcapture_and_restored_baseline_use_keep_history(self):
        methods_before=self.call('activation')['accepted']
        proposal=self.evaluated_candidate()
        decision=self.application_decision(proposal)
        self.restore(self.candidate)  # External owner applies; engine does not copy code.
        adopted=self.call('adopt',proposal['id'],'--file',str(decision))
        self.assertEqual(adopted['scope'],'external-artifact')
        self.assertEqual(self.call('activation')['accepted'],methods_before)
        post=self.captured_task('post-0','post-adoption',proposal['id'])
        self.assertEqual(post['observation']['artifacts']['native-context']['id'],'harness-v2')
        before=self.call('proposal-outcome',proposal['id'])
        self.assertEqual(before['post_adoption']['tasks'],1)
        self.restore(self.baseline)
        self.call('rollback','harness-v1','--authority','fixture restore','--note','Baseline files restored externally')
        restored=self.captured_task('restored-baseline')
        self.assertEqual(restored['observation']['artifacts']['native-context']['id'],'harness-v1')
        after=self.call('proposal-outcome',proposal['id'])
        self.assertEqual(after['post_adoption']['observation_ids'],['post-0'])
        self.assertEqual(after['excluded'],[])
        self.assertEqual(self.call('activation')['accepted'],methods_before)

    def test_native_records_loaded_modules_and_refuses_disk_change_before_capture(self):
        engine = Path(__file__).resolve().parents[1]
        copied = self.root / 'engine'
        copied.mkdir()
        for source in engine.glob('*.py'):
            shutil.copyfile(source, copied / source.name)
        script = self.write('native_probe.py', '''import hashlib,json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import native, onboard, rsie_core as core
root=Path(sys.argv[2]); engine=Path(sys.argv[1]); project=root/'project'; project.mkdir()
onboard.onboard(root/'agents','native-fixture',root/'methods.json','codex')
config=root/'agents/native-fixture/config.json'
c=json.loads(config.read_text()); c['artifact_locations']={'native-context':str(engine)}; config.write_text(json.dumps(c))
files=[]
for name in ('native.py','host.py','rsie_core.py'):
    source=engine/name; snapshot=root/'native-snapshots'/name; snapshot.parent.mkdir(exist_ok=True)
    snapshot.write_bytes(source.read_bytes())
    files.append(dict(relative_path=name,snapshot_path=str(snapshot),sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest()))
p=dict(id='native-protocol',version=1,task_family='source-review',eligible_hosts=['codex'],eligible_surfaces=['text'],authority='fixture',budget='fixture',metric_definitions={k:'actual' for k in ('source_compliance','task_success','corrections','reminders','wall_minutes','review_minutes','usage')},artifacts={'native-context':dict(id='native-v1',name='native-context',kind='harness',files=files)})
path=root/'native-protocol.json'; path.write_text(json.dumps(p)); core.run(config,['protocol-freeze','--file',str(path)])
manifest=native.enroll(project,config,'codex','fixture-project')
event=dict(hook_event_name='SessionStart',session_id='session',cwd=str(project)); native.handle(manifest,event)
for i in range(2):
    event.update(hook_event_name='UserPromptSubmit',prompt='Read source '+str(i)); native.handle(manifest,event)
    turn=native.status(manifest)['sessions']['session']['current']
    source=root/('source-'+str(i)+'.txt'); source.write_text('actual source')
    core.run(config,['task-read',turn['task_id'],'--path',str(source),'--note','source read'])
    text=native.refresh(manifest,'session')['hookSpecificOutput']['additionalContext']
    result=json.loads(text.split('Current result template (null fields REQUIRE actual observations; not valid until filled): ',1)[1].split('\\n',1)[0])
    assert result['artifact_use']['native-context']['origin']=='native-loaded-modules',result
    use=result['artifact_use']['native-context']; evidence=json.loads(Path(use['evidence']['path']).read_text())
    assert evidence['task_id']==turn['task_id'] and evidence['session_id']=='session'
    assert len(evidence['modules'])==3
    result.update(method_step='source read',visible_output='source checked',source_available=True,source_before_judgment='success',corrections=0,reminders=0,experience_disposition='success',task_success=True,signals=[])
    turn=native.status(manifest)['sessions']['session']['current']; Path(turn['result_path']).write_text(json.dumps(result))
    if i==0:
        assert native.finalize(manifest,'session')['disposition']=='captured'
    else:
        (engine/'host.py').write_text((engine/'host.py').read_text()+'\\n# changed after module load\\n')
        try: native.finalize(manifest,'session')
        except core.WorkflowError as error:
            assert 'loaded' in str(error).lower(),str(error)
        else: raise AssertionError('changed executing module accepted')
print(json.dumps(dict(positive_capture=True,changed_module_refused=True)))
''')
        result = subprocess.run([sys.executable, '-B', str(script), str(copied), str(self.root)],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), dict(positive_capture=True, changed_module_refused=True))

    def assert_atomic_refusal(self, *args, error):
        before=(self.root/'state.json').read_bytes()
        self.call(*args,error=error)
        self.assertEqual((self.root/'state.json').read_bytes(),before)

    def test_manifest_refusals_and_selected_file_scope_are_atomic(self):
        self.protocol=self.freeze()
        original=json.loads((self.root/'protocol.json').read_text())
        for label,change,error in (
            ('duplicate',lambda m:m['files'].append(copy.deepcopy(m['files'][0])),'Duplicate'),
            ('escape',lambda m:m['files'][0].update(relative_path='../escape.py'),'escapes'),
            ('live-snapshot',lambda m:m['files'][0].update(snapshot_path=str(self.root/'applied/main.py')),'separate'),
        ):
            spec=copy.deepcopy(original);spec.update(id='invalid-'+label,version=2);change(spec['artifacts']['native-context'])
            self.assert_atomic_refusal('protocol-freeze','--file',str(self.write(label+'.json',spec)),error=error)
        self.write('applied/unrelated.txt','Outside the declared selected file set')
        self.call('activation')  # No claim of integrity for undeclared directory members.
        (self.root/'applied/helper.py').unlink()
        self.assert_atomic_refusal('activation',error='file')
        self.restore(self.baseline)
        self.write('snapshots/harness-v1/helper.py','changed snapshot')
        self.assert_atomic_refusal('protocol-read','artifact-protocol',error='snapshot changed')

    def test_candidate_member_loss_and_config_remapping_are_refused(self):
        proposal=self.prepared_candidate()
        spec=json.loads((self.root/'proposal.json').read_text())
        spec['id']='dropped-member';spec['candidate']['id']='harness-v3';spec['candidate']['files']=spec['candidate']['files'][:1]
        self.assert_atomic_refusal('propose','--file',str(self.write('dropped.json',spec)),error='file set')
        config=json.loads(self.config.read_text());config['artifact_locations']['native-context']='another-location'
        self.config.write_text(json.dumps(config))
        self.assert_atomic_refusal('activation',error='configured location changed')

    def test_capture_rejects_wrong_task_identity_and_changed_use_receipt(self):
        self.protocol=self.freeze()
        for tid,mutate,error in (
            ('wrong-task',lambda r:r['artifact_use']['native-context'].update(task_id='other-task'),'artifact'),
            ('changed-use',lambda r:self.write('changed-use.use.txt','different evidence'),'Evidence changed'),
            ('wrong-artifact',lambda r:r['artifact_versions']['native-context'].update(id='unapproved'),'artifact'),
        ):
            with self.assertRaisesRegex(core.WorkflowError,error):
                self.captured_task(tid,before_capture=mutate)
            state=self.call('inspect')
            self.assertNotIn(tid,state.get('observations',{}))
            self.assertEqual(state['tasks'][tid]['status'],'running')

    def test_unapproved_application_frozen_adoption_and_stale_approval_are_refused(self):
        proposal=self.evaluated_candidate()
        decision=self.application_decision(proposal)
        self.restore(self.candidate)
        self.assert_atomic_refusal('activation',error='Applied artifact')
        self.call('freeze','--authority','fixture','--note','freeze adoption')
        self.assert_atomic_refusal('adopt',proposal['id'],'--file',str(decision),error='frozen')
        self.call('unfreeze','--authority','fixture','--note','resume fixture')
        self.call('adopt',proposal['id'],'--file',str(decision))
        self.write('approval.txt','Approval changed after adoption')
        self.assert_atomic_refusal('activation',error='Evidence changed')

    def test_presence_without_consumption_cannot_close_or_bypass_host_capture(self):
        self.protocol=self.freeze()
        spec=dict(id='unused',owner='fixture',outcome='read source',acceptance='checked',resume_action='return',
                  next_action='read',environment='local',route='manual',authority='fixture',register_ref='project',
                  constraints=['source check'],remaining=['read'])
        self.call('task-create','--file',str(self.write('unused.json',spec)))
        self.call('task-brief','unused');self.call('task-start','unused')
        source=self.write('unused-source.txt','checked')
        self.call('task-read','unused','--path',str(source),'--note','actual source checked')
        self.assert_atomic_refusal('task-complete','unused','--note','source checked',error='Missing task-specific artifact use')
        self.assert_atomic_refusal('observe-record','--file',str(self.write('bypass.json',{})),error='host capture')

    def test_public_native_shaped_use_remains_operator_reported(self):
        self.protocol=self.freeze()
        self.captured_task('operator',complete=False)
        spec=json.loads((self.root/'operator.use.json').read_text())
        modules={'invented-module.py':'invented-hash'}
        spec.update(native_modules=modules)
        spec['evidence']=str(self.write('forged-native.json',dict(task_id='operator',session_id='invented',modules=modules)))
        # Exercise the public parser without an existing capture masking origin.
        task=json.loads((self.root/'operator.task.json').read_text());task['id']='forged'
        self.call('task-create','--file',str(self.write('forged.task.json',task)))
        self.call('task-brief','forged');self.call('task-start','forged')
        self.write('forged-native.json',dict(task_id='forged',session_id='invented',modules=modules))
        reported=self.call('task-artifact-use','forged','--file',str(self.write('forged.use.json',spec)))
        self.assertEqual(reported['origin'],'operator-reported')
        self.assertNotIn('modules',reported)

    def test_captured_use_cannot_be_replaced_before_completion(self):
        self.protocol=self.freeze()
        captured=self.captured_task('captured',complete=False)
        original=self.root/'captured.use.json'
        repeated=self.call('task-artifact-use','captured','--file',str(original))
        self.assertEqual(repeated['evidence']['sha256'],captured['observation']['artifact_use']['native-context']['evidence']['sha256'])
        replacement=json.loads(original.read_text())
        replacement['evidence']=str(self.write('replacement.txt','new unrelated consumption claim'))
        self.assert_atomic_refusal('task-artifact-use','captured','--file',str(self.write('replacement.json',replacement)),
                                  error='captured artifact use')
        self.call('task-complete','captured','--note','Original captured proof retained')

    def test_new_native_process_allows_new_task_after_completed_turn_same_session(self):
        engine=Path(__file__).resolve().parents[1]; copied=self.root/'fresh-engine';copied.mkdir()
        for source in engine.glob('*.py'):
            shutil.copyfile(source,copied/source.name)
        script=self.write('session_probe.py','''import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import native,onboard,rsie_core as core
root=Path(sys.argv[2]);project=root/'fresh-project'
if sys.argv[3]=='first':
    project.mkdir();onboard.onboard(root/'fresh-agents','fixture',root/'methods.json','codex')
    manifest=native.enroll(project,root/'fresh-agents/fixture/config.json','codex','project')
else: manifest=project/'.rsie-native/codex.json'
event=dict(hook_event_name='UserPromptSubmit',session_id='same-session',cwd=str(project),prompt=sys.argv[3])
text=native.handle(manifest,event)['hookSpecificOutput']['additionalContext']
turn=native.status(manifest)['sessions']['same-session']['current']
if sys.argv[3]=='first':
    result=json.loads(text.split('Current result template (null fields REQUIRE actual observations; not valid until filled): ',1)[1].split('\\n',1)[0])
    result.update(method_step='checked source',visible_output='checked',source_available=True,source_before_judgment='success',corrections=0,reminders=0,experience_disposition='success',task_success=True,signals=[])
    config=root/'fresh-agents/fixture/config.json';source=root/'fresh-source.txt';source.write_text('actual source')
    core.run(config,['task-read',turn['task_id'],'--path',str(source),'--note','checked'])
    text=native.refresh(manifest,'same-session')['hookSpecificOutput']['additionalContext']
    current=json.loads(text.split('Current result template (null fields REQUIRE actual observations; not valid until filled): ',1)[1].split('\\n',1)[0]);result['delivery_sha256']=current['delivery_sha256']
    turn=native.status(manifest)['sessions']['same-session']['current'];Path(turn['result_path']).write_text(json.dumps(result))
    assert native.finalize(manifest,'same-session')['disposition']=='captured'
print(json.dumps(dict(task_id=turn['task_id'],new_turn=True)))
''')
        first=subprocess.run([sys.executable,'-B',str(script),str(copied),str(self.root),'first'],capture_output=True,text=True,timeout=30)
        self.assertEqual(first.returncode,0,first.stdout+first.stderr)
        (copied/'host.py').write_text((copied/'host.py').read_text()+'\n# external source update between completed tasks\n')
        second=subprocess.run([sys.executable,'-B',str(script),str(copied),str(self.root),'second'],capture_output=True,text=True,timeout=30)
        self.assertEqual(second.returncode,0,second.stdout+second.stderr)
        self.assertNotEqual(json.loads(first.stdout)['task_id'],json.loads(second.stdout)['task_id'])

    def adopted_candidate(self):
        proposal=self.evaluated_candidate();decision=self.application_decision(proposal)
        self.restore(self.candidate);self.call('adopt',proposal['id'],'--file',str(decision))
        return proposal

    def artifact_verdict(self,proposal,value,error=None):
        path=self.write('verdict-'+value+'.json',dict(verdict=value,rationale='Observed fixture evidence',authority='fixture owner'))
        if error:
            return self.assert_atomic_refusal('verdict',proposal['id'],'--file',str(path),error=error)
        return self.call('verdict',proposal['id'],'--file',str(path))

    def test_artifact_inconclusive_verdict_allows_sparse_observations(self):
        proposal=self.adopted_candidate()
        verdict=self.artifact_verdict(proposal,'inconclusive')
        self.assertEqual(verdict['verdict'],'inconclusive');self.assertEqual(verdict['post_adoption_observations'],0)

    def test_artifact_retained_verdict_requires_counts_quality_and_fresh_applied_bytes(self):
        proposal=self.adopted_candidate()
        self.artifact_verdict(proposal,'retained',error='5 post-adoption')
        for i in range(5):self.captured_task('retain-'+str(i),'post-adoption',proposal['id'])
        self.write('applied/main.py','changed after last capture')
        self.artifact_verdict(proposal,'retained',error='Applied artifact')
        self.restore(self.candidate)
        self.assertEqual(self.artifact_verdict(proposal,'retained')['verdict'],'retained')
        self.assertEqual(self.call('lineage',proposal['id'])['unresolved'],[])
        self.write('applied/main.py','drift after retention')
        self.assertEqual(self.call('lineage',proposal['id'])['unresolved'],[proposal['id']])

    def test_artifact_retained_verdict_refuses_unknown_source_quality(self):
        proposal=self.adopted_candidate()
        for i in range(5):
            self.captured_task('quality-'+str(i),'post-adoption',proposal['id'],
                               before_capture=(lambda r:r.update(source_before_judgment='unknown')) if i==0 else None)
        self.artifact_verdict(proposal,'retained',error='unknown after adoption')

    def test_artifact_reverted_verdict_requires_verified_restored_baseline(self):
        proposal=self.adopted_candidate()
        self.artifact_verdict(proposal,'reverted',error='still accepted')
        self.restore(self.baseline)
        self.artifact_verdict(proposal,'reverted',error='Applied artifact')
        self.call('rollback','harness-v1','--authority','fixture restore','--note','Baseline restored')
        self.assertEqual(self.artifact_verdict(proposal,'reverted')['verdict'],'reverted')


if __name__ == '__main__':
    unittest.main()
