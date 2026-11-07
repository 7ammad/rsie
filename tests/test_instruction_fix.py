import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from instruction_fix import reconcile


class InstructionPromotion(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = self.root / "AGENTS.md"
        self.original = b"Unrelated policy\r\n"
        self.target.write_bytes(self.original)
        inbox = self.root / "independently-reviewed"
        inbox.mkdir()
        self.receipt = inbox / "case.json"
        runs = []
        for i in range(4):
            trace = self.root / f"{i}.jsonl"
            events = [{"type": "thread.started", "thread_id": str(i)}, {"type": "turn.completed"}]
            data = "\n".join(map(json.dumps, events)).encode()
            trace.write_bytes(data)
            runs.append(dict(session=str(i), trace=str(trace), sha256=hashlib.sha256(data).hexdigest(),
                             arm="treated" if i % 2 else "control", passed=bool(i % 2)))
        self.proof = dict(id="preview-v1", proposer="writer", reviewer="reader", source="incident-1",
                          instruction="Verify the preview URL.", runs=runs)
        self.save()

    def save(self):
        self.receipt.write_text(json.dumps(self.proof))

    def test_install_repeat_restore_and_respect_rollback(self):
        self.assertEqual(reconcile(self.root, self.target)[0]["status"], "installed")
        after = self.target.read_bytes()
        self.assertTrue(after.startswith(self.original))
        reconcile(self.root, self.target)
        self.assertEqual(self.target.read_bytes(), after)
        reconcile(self.root, self.target, "preview-v1")
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(reconcile(self.root, self.target)[0]["status"], "rolled-back")

    def test_cannot_erase_later_changes(self):
        reconcile(self.root, self.target)
        self.target.write_bytes(self.target.read_bytes() + b"new edit")
        self.assertIn("error", reconcile(self.root, self.target, "preview-v1")[0])
        self.assertTrue(self.target.read_bytes().endswith(b"new edit"))

    def test_failed_hypothesis_and_changed_trace(self):
        self.proof["runs"][1]["passed"] = False
        self.save()
        self.assertIn("error", reconcile(self.root, self.target)[0])
        self.proof["runs"][1]["passed"] = True
        self.save()
        Path(self.proof["runs"][1]["trace"]).write_bytes(b"changed")
        self.assertIn("error", reconcile(self.root, self.target)[0])
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_absent_target_restored(self):
        self.target.unlink()
        self.assertEqual(reconcile(self.root, self.target)[0]["status"], "installed")
        self.assertEqual(reconcile(self.root, self.target, "preview-v1")[0]["status"], "rolled-back")
        self.assertFalse(self.target.exists())

    def test_duplicate_instruction_owner_rejected(self):
        reconcile(self.root, self.target)
        before = self.target.read_bytes()
        self.proof["id"] = "another"
        self.receipt = self.receipt.with_name("duplicate.json")
        self.save()
        rows = reconcile(self.root, self.target)
        self.assertTrue(any(row.get("status") == "installed" for row in rows))
        self.assertTrue(any("error" in row for row in rows))
        self.assertEqual(self.target.read_bytes(), before)
