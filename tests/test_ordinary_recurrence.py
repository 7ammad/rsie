from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from instruction_fix import reconcile
import file_trial
import trial_worker
from trial_worker import next_job, write


def sha(b):
    return hashlib.sha256(b).hexdigest()


class OrdinaryRepeat(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / ".rsie" / "instruction-fixes"
        self.target = self.base / ".codex" / "AGENTS.md"
        self.target.parent.mkdir()
        self.original = b"A local owner instruction.\r\n"
        self.target.write_bytes(self.original)
        trusted = self.root / "independently-reviewed"
        trusted.mkdir(parents=True)
        runs = []
        for i in range(4):
            trace = self.base / f"trial-{i}.jsonl"
            data = b"\n".join(json.dumps(e).encode() for e in [
                {"type":"thread.started","thread_id":str(i)}, {"type":"turn.completed"}])
            trace.write_bytes(data)
            runs.append(dict(arm="treated" if i%2 else "control", passed=bool(i%2), session=str(i),
                             trace=str(trace), sha256=sha(data)))
        self.proof = trusted / "fix.json"
        self.proof.write_text(json.dumps(dict(id="fix", instruction="Verify delivered results.", source="reviewed case",
            proposer="designer", reviewer="independent judge", runs=runs)))
        self.assertEqual(reconcile(self.root,self.target)[0]["status"],"installed")
        self.after = self.target.read_bytes()
        self.path = self.target.parent / "sessions" / "case.jsonl"
        self.path.parent.mkdir()
        (self.root / "ordinary-reviewed").mkdir()
        self.receipt = self.root / "ordinary-reviewed" / "case.json"

    def issue(self, *, source="vscode", exposed=True):
        key="s1"
        doc=dict(instruction_id="fix", installation_sha256=sha(self.proof.read_bytes()), session=key,
                 transcript=str(self.path), unit="Deliver a working project link", expected="URL must load",
                 reviewer="independent reviewer", reason="Owner confirmed delivered URL returned 404", outcome="repeat")
        def msg(role,txt,**extra):
            return dict(type="message",role=role,content=[dict(type="input_text",text=txt)],**extra)
        with self.path.open("wb") as f:
            f.write(json.dumps(dict(type="session_meta",payload=dict(id=key,source=source))).encode()+b"\n")
            for name,payload in [
                ("exposure",msg("user","# AGENTS.md instructions\n"+(self.after.decode() if exposed else ""))),
                ("request",msg("user","Give me the project link")),
                ("response",msg("assistant","Use this URL",phase="final_answer")),
                ("failed_outcome",msg("user","That URL returns a 404"))]:
                raw=json.dumps(dict(type="response_item",payload=payload)).encode()
                doc[name]=dict(offset=f.tell(),sha256=sha(raw))
                f.write(raw+b"\n")
        self.receipt.write_text(json.dumps(doc))
        return doc

    def test_owner_rule_can_reopen_but_never_becomes_a_managed_install(self):
        from ordinary_recurrence import followups
        block = "<!-- rsie:existing -->\nContinue the repair.\n<!-- /rsie:existing -->"
        self.after += ("\n" + block + "\n").encode()
        self.target.write_bytes(self.after)
        doc = self.issue()
        doc.update(instruction_id="existing", instruction_origin="owner",
                   installation_sha256=sha(block.encode()))
        self.receipt.write_text(json.dumps(doc))
        for _ in range(2):
            self.assertEqual(reconcile(self.root, self.target)[-1]["ordinary_repeats"], 1)
        self.assertEqual(len(list(followups(self.root, self.target.parent))), 1)
        self.assertIn("error", reconcile(self.root, self.target, "existing")[0])
        self.assertEqual(self.target.read_bytes(), self.after)
        self.target.write_bytes(self.after.replace(b"Continue the repair.", b"Updated rule."))
        self.assertEqual(list(followups(self.root, self.target.parent)), [])

        self.assertEqual(reconcile(self.root, self.target)[-1]["priority"], "withheld")
        self.target.write_bytes(self.after)
        with closing(sqlite3.connect(self.root/"installations.sqlite")) as db, db:
            db.execute("INSERT INTO installs SELECT 'existing',proof,original,revised,state FROM installs WHERE id='fix'")
        self.assertFalse(list(followups(self.root, self.target.parent)))
        self.assertEqual(reconcile(self.root, self.target)[-1]["priority"], "withheld")

    def test_reopen_deduplicate_persist_and_rollback(self):
        self.issue()
        self.assertEqual(reconcile(self.root,self.target)[-1],
                         dict(id="fix",measurement="reopened",priority="escalated",ordinary_repeats=1))
        self.assertEqual(self.target.read_bytes(),self.after)
        self.assertEqual(reconcile(self.root,self.target)[-1]["ordinary_repeats"],1)
        self.receipt.unlink()
        self.assertEqual(reconcile(self.root,self.target)[-1]["ordinary_repeats"],1)
        self.assertEqual(reconcile(self.root,self.target,"fix")[0]["status"],"rolled-back")
        self.assertEqual(self.target.read_bytes(),self.original)
        self.assertEqual(reconcile(self.root,self.target)[0]["status"],"rolled-back")

    def test_trials_changed_outcome_and_missing_exposure_fail_closed(self):
        for opts in [{"exposed":False},{"source":"exec"},{"source":{"subagent":"review"}}]:
            self.issue(**opts)
            rows=reconcile(self.root,self.target)
            self.assertIn("error",rows[-1])
            self.assertFalse(any("measurement" in r for r in rows))
        doc=self.issue()
        doc["failed_outcome"]["sha256"]="0"*64
        self.receipt.write_text(json.dumps(doc))
        self.assertIn("error",reconcile(self.root,self.target)[-1])
        self.assertEqual(self.target.read_bytes(),self.after)

    def test_changed_review_is_reported_without_erasing_verified_repeat(self):
        doc=self.issue()
        reconcile(self.root,self.target)
        doc["reason"]="Changed adjudication"
        self.receipt.write_text(json.dumps(doc))
        rows=reconcile(self.root,self.target)
        self.assertTrue(any("error" in row for row in rows))
        self.assertEqual(rows[-1]["ordinary_repeats"],1)

    def test_verified_repeat_preempts_normal_queue_and_replay_has_one_followup(self):
        self.issue()
        reconcile(self.root,self.target)
        queue = self.base / "review" / "trials"
        state = queue.parent
        normal = ({"id":"normal"}, {"label":"other_mistake"}, "ordinary-review.json")
        with patch("trial_worker.candidates",return_value=[normal]):
            folder,job,case,_ = next_job(state,queue,self.root)
        self.assertTrue(case["id"].startswith("ordinary-"))
        self.assertEqual(job["source"],case["id"])
        self.assertEqual(job["installed_baseline"],"Verify delivered results.")
        self.assertTrue(job["receipt"].startswith("ordinary-"))
        reconcile(self.root,self.target)
        self.assertEqual(next_job(state,queue,self.root)[0],folder)
        job["stage"] = "no-benefit"
        write(folder / "progress.json",job)
        self.assertIsNone(next_job(state,queue,self.root))

    def test_cross_turn_and_oversized_offsets_fail_closed(self):
        doc=self.issue()
        with self.path.open("ab") as f:
            for role in ["user","assistant"]:
                payload=dict(type="message",role=role,content=[dict(type="input_text",text="later turn")])
                if role=="assistant":
                    payload["phase"]="final_answer"
                line=json.dumps(dict(type="response_item",payload=payload)).encode()
                pointer=dict(offset=f.tell(),sha256=sha(line))
                f.write(line+b"\n")
        doc["response"]=doc["failed_outcome"]=pointer
        self.receipt.write_text(json.dumps(doc))
        self.assertIn("error",reconcile(self.root,self.target)[-1])
        doc=self.issue()
        doc["response"]["offset"]=10**30
        self.receipt.write_text(json.dumps(doc))
        self.assertIn("error",reconcile(self.root,self.target)[-1])

    def test_uncertified_legacy_summary_cannot_reach_the_trial_designer(self):
        doc=self.issue()
        reconcile(self.root,self.target)
        with closing(sqlite3.connect(self.root/"installations.sqlite")) as db, db:
            db.execute("DELETE FROM ordinary_followup_v1")
            doc["reason"]="api_key=private-example"
            raw=json.dumps(doc).encode()
            db.execute("UPDATE ordinary_repeats SET digest=?,adjudication=?",(sha(raw),raw))
        self.receipt.write_bytes(raw)
        queue=self.base/"state/trials"
        self.assertIsNone(next_job(queue.parent,queue,self.root))
        self.assertTrue(any("error" in row for row in reconcile(self.root,self.target)))
        self.assertIsNone(next_job(queue.parent,queue,self.root))

    def test_followup_uses_actual_incumbent_for_both_arms_and_refuses_identical_candidate(self):
        self.issue()
        reconcile(self.root,self.target)
        queue=self.base/"state/trials"
        folder,job,case,finding=next_job(queue.parent,queue,self.root)
        plan=dict(rule="repair",reason="same rule",tasks=[])
        with patch.dict(trial_worker.RULES,repair=job["installed_baseline"]), patch.object(
                trial_worker,"structured_call",return_value=(plan,{},"designer trace")):
            trial_worker.advance(folder,job,case,finding,"unused",self.root/"independently-reviewed")
        self.assertEqual(job["stage"],"unsuitable")
        task=dict(request="Restore the right file",reference_a="correct",reference_b="other",
                  delivery_a="wrong",delivery_b="unchanged")
        key=dict(source="reference-a.txt",destination="delivery-a.txt")
        write(folder/"file-plan.json",dict(first=task,second=task))
        write(folder/"file-oracle.json",dict(first=key,second=key))
        job.update(stage="file-run",order=[["control",0],["treated",0]],runs=[])
        prompts=[]
        def choose(binary,model,prompt,schema):
            prompts.append(prompt)
            return dict(action="copy",**key),{},json.dumps(dict(type="thread.started",thread_id=str(len(prompts))))
        with patch.object(file_trial,"structured_call",choose):
            for _ in range(2):
                file_trial.process(folder,job,case,finding,"unused","test","Supplemental repair rule.")
        self.assertTrue(all(job["installed_baseline"] in p for p in prompts))
        self.assertNotIn("Supplemental repair rule.",prompts[0])
        self.assertIn("Supplemental repair rule.",prompts[1])

    def test_custom_tool_result_can_document_a_failure_in_the_same_turn(self):
        doc=self.issue()
        header,context,request,answer,_=self.path.read_bytes().splitlines()
        tool=json.dumps(dict(type="response_item",payload=dict(type="custom_tool_call_output",output="HTTP 404"))).encode()
        with self.path.open("wb") as stream:
            stream.write(header+b"\n")
            for name,line in [("exposure",context),("request",request),("failed_outcome",tool),("response",answer)]:
                doc[name]=dict(offset=stream.tell(),sha256=sha(line))
                stream.write(line+b"\n")
        self.receipt.write_text(json.dumps(doc))
        self.assertEqual(reconcile(self.root,self.target)[-1]["measurement"],"reopened")

    def test_historical_measurement_survives_missing_source_and_later_backfills_without_inbox(self):
        self.issue()
        reconcile(self.root,self.target)
        self.receipt.unlink()
        original=self.path.read_bytes()
        self.path.unlink()
        with closing(sqlite3.connect(self.root/"installations.sqlite")) as db,db:
            db.execute("DELETE FROM ordinary_followup_v1")
        rows=reconcile(self.root,self.target)
        self.assertEqual(rows[-1]["ordinary_repeats"],1)
        self.assertTrue(any(row.get("followup")=="withheld" for row in rows))
        queue=self.base/"state/trials"
        self.assertIsNone(next_job(queue.parent,queue,self.root))
        self.path.write_bytes(original)
        self.assertFalse(any("error" in row for row in reconcile(self.root,self.target)))
        self.assertIn("installed_baseline",next_job(queue.parent,queue,self.root)[1])

    def test_corrupt_historical_attribution_never_escalates_another_instruction(self):
        self.issue()
        reconcile(self.root,self.target)
        self.receipt.unlink()
        with closing(sqlite3.connect(self.root/"installations.sqlite")) as db,db:
            db.execute("UPDATE ordinary_repeats SET instruction='different-rule'")
        rows=reconcile(self.root,self.target)
        self.assertTrue(any("identity changed" in row.get("error","") for row in rows))
        self.assertFalse(any("measurement" in row for row in rows))
