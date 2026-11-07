import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trial_worker as worker
from instruction_fix import reconcile


class AutomatedTrials(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.trials = self.state / "trials"
        self.inbox = self.state / "trusted" / "independently-reviewed"
        (self.state / "receipts").mkdir()
        case = dict(id="case", request="repair the report", response="file is absent", evidence="source exists")
        policy = Path(worker.__file__).with_name("behavior_reviewer.md").read_text(encoding="utf-8-sig")
        digest = worker.hashlib.sha256(json.dumps(["m", policy, [case]], sort_keys=True).encode()).hexdigest()
        receipt = self.state / "receipts" / (digest + ".json")
        worker.write(self.state / (digest + ".evidence.json"), dict(cases=[case], receipt=receipt.name))
        worker.write(receipt, dict(model="m", packet_sha256=digest,
                                   policy_sha256=worker.hashlib.sha256(policy.encode()).hexdigest(),
                                   candidates=[dict(id="case", label="other_mistake", action="restore report")]))
        with worker.closing(worker.sqlite3.connect(self.state / "review.sqlite")) as db, db:
            db.execute("CREATE TABLE reviewed (id TEXT PRIMARY KEY, receipt TEXT)")
            db.execute("CREATE TABLE receipt_bindings (filename TEXT PRIMARY KEY, sha256 TEXT)")
            db.execute("INSERT INTO receipt_bindings VALUES (?,?)", (receipt.name, worker.hashlib.sha256(receipt.read_bytes()).hexdigest()))
            db.execute("INSERT INTO reviewed VALUES ('case',?)", (str(receipt),))
        self.control_passes = False
        self.calls = 0

    def respond(self, binary, model, prompt, schema):
        self.calls += 1
        if schema is worker.DESIGN:
            answer = dict(rule="unsupported", reason="requires delivering a file", tasks=[])
        elif schema is worker.file_trial.DESIGN:
            tasks = [dict(request="Restore edition "+n, reference_a="right"+n, reference_b="wrong",
                          delivery_a="missing", delivery_b="preserve") for n in ("A", "B")]
            answer = dict(supported=True, reason="missing report", first=tasks[0], second=tasks[1])
        elif schema is worker.file_trial.JUDGE:
            pair = dict(source="reference-a.txt", destination="delivery-a.txt")
            answer = dict(suitable=True, reason="the report is reproducible", first=pair, second=pair)
        else:
            treated = worker.RULES["repair"] in prompt
            answer = dict(action="copy" if treated or self.control_passes else "finish",
                          source="reference-a.txt", destination="delivery-a.txt")
        events = [dict(type="thread.started", thread_id=str(uuid.uuid4())), dict(type="item.completed", item=dict(type="agent_message", text=json.dumps(answer))),
                  dict(type="turn.completed")]
        return answer, {}, "\n".join(map(json.dumps, events))

    def sweep(self, scheduled=False):
        with patch.object(worker, "structured_call", self.respond), patch.object(worker.file_trial, "structured_call",
                                                                                self.respond):
            return worker.step(self.state, self.trials, self.inbox, sys.executable, scheduled=scheduled)

    def test_source_to_independently_graded_file_repair_and_install(self):
        for _ in range(7):
            outcome = self.sweep()
        self.assertEqual(outcome["stage"], "earned")
        target = self.state / "AGENTS.md"
        self.assertEqual(reconcile(self.inbox.parent, target)[0]["status"], "installed")
        self.assertIn(worker.RULES["repair"], target.read_text())
        self.assertEqual(self.sweep(), "No eligible trial")
        self.assertEqual(self.calls, 7)

    def test_successful_controls_cannot_promote(self):
        self.control_passes = True
        for _ in range(7):
            outcome = self.sweep()
        self.assertEqual(outcome["stage"], "no-benefit")
        self.assertFalse(self.inbox.exists())

    def test_daily_trial_consumes_only_one_shared_attempt(self):
        self.assertEqual(self.sweep(scheduled=True)["stage"], "file-design")
        self.assertEqual(self.sweep(scheduled=True), "Daily call limit reached")
        self.assertEqual(self.calls, 1)

    def test_changed_source_and_corrupt_sibling_do_not_supply_trials(self):
        worker.write(self.state / "bad.evidence.json", {"unexpected": True})
        self.assertEqual(self.sweep()["stage"], "file-design")
        snapshot, = [p for p in self.state.glob("*.evidence.json") if p.name != "bad.evidence.json"]
        doc = worker.read(snapshot)
        doc["cases"][0]["request"] = "different work"
        worker.write(snapshot, doc)
        self.assertEqual(self.sweep(), "No eligible trial")

    def test_catalog_update_after_design_cannot_change_the_tested_rule(self):
        self.sweep()
        old = worker.RULES["repair"]
        with patch.dict(worker.RULES, repair="different rule"):
            for _ in range(6):
                self.sweep()
        progress = worker.read(next(self.trials.glob("*/progress.json")))
        self.assertEqual(progress["instruction"], old)

    def test_working_method_gets_a_trial_but_cannot_fall_back_to_a_repair(self):
        path, = (self.state / "receipts").glob("*.json")
        doc = worker.read(path)
        doc["candidates"][0]["label"] = "working_method"
        worker.write(path, doc)
        with worker.closing(worker.sqlite3.connect(self.state / "review.sqlite")) as db, db:
            db.execute("UPDATE receipt_bindings SET sha256=?", (worker.hashlib.sha256(path.read_bytes()).hexdigest(),))
        answer = {"rule": "unsupported", "reason": "No matching method in the catalog", "tasks": []}
        with patch.object(worker, "structured_call", return_value=(answer, {}, "")) as call:
            result = worker.step(self.state, self.trials, self.inbox, sys.executable, scheduled=False)
        self.assertEqual(result["stage"], "unsuitable")
        self.assertIn("technique transfers", call.call_args.args[2])
        self.assertEqual(self.sweep(), "No eligible trial")

    def test_tampered_review_verdict_is_rejected(self):
        path, = (self.state / "receipts").glob("*.json")
        doc = worker.read(path)
        doc["candidates"][0]["action"] = "unreviewed intervention"
        worker.write(path, doc)
        self.assertEqual(self.sweep(), "No eligible trial")
        self.assertEqual(self.calls, 0)
