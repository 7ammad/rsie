"""Host contract tests at its command interface."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import host  # noqa: E402
import rsie_core  # noqa: E402


class HostContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.json"
        self.seed = json.loads((ROOT / "examples" / "methods.json").read_text(encoding="utf8"))
        (self.root / "methods.json").write_text(json.dumps(self.seed), encoding="utf8")
        self.config.write_text(json.dumps({"agent_id": "host-test", "state_path": "state.json", "evidence_dir": "evidence", "methods_path": "methods.json"}), encoding="utf8")
        rsie_core.run(self.config, ["init"])
        task = {"id": "task-1", "owner": "Operator", "outcome": "exercise host contract", "acceptance": "evidence attributed", "resume_action": "apply method", "next_action": "apply method", "environment": "local", "route": "manual", "authority": "Operator", "register_ref": "project-1", "constraints": ["preserve source"], "remaining": ["capture result"]}
        self._write("task.json", task)
        rsie_core.run(self.config, ["task-create", "--file", "task.json"])

    def _write(self, name, value):
        path = self.root / name
        path.write_text(json.dumps(value), encoding="utf8")
        return path

    def _deliver(self):
        return host.deliver(self.config, "codex", "task-1", "project-1", "evidence/delivery.json", "text")

    def _result(self, receipt, **changes):
        result = {"delivery_sha256": receipt["receipt_sha256"], "agent_id": "host-test",
                  "host": receipt["host"], "surface": "text", "task_id": "task-1", "project": "project-1",
                  "observation_id": "host-check-1", "method_versions": {
                      k: {"id": v["id"], "sha256": v["sha256"]} for k, v in receipt["methods"].items()},
                  "method_step": "Read source before judgment", "visible_output": "Source checked",
                  "source_before_judgment": "success", "source_available": True,
                  "corrections": 0, "reminders": 0}
        result.update(changes)
        return result

    def test_explicit_additional_manual_host_delivers_and_captures(self):
        receipt = host.deliver(self.config, "custom-agent", "task-1", "project-1", "evidence/delivery.json")
        captured = host.capture(self.config, "evidence/delivery.json", self._write("result.json", self._result(receipt)))
        self.assertEqual(captured["observation"]["host"], "custom-agent")
        self.assertFalse(receipt["automatic_activation_verified"])
        self.assertFalse(receipt["voice_verified"])
        with self.assertRaises(rsie_core.WorkflowError):
            host.deliver(self.config, "../bad-host", "task-1", "project-1", "evidence/bad.json")

    def test_capture_source_hash_requires_artifact_pair(self):
        receipt = self._deliver()
        before = rsie_core.run(self.config, ["inspect"])
        result = self._result(receipt, source_sha256="a" * 64)
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))
        self.assertEqual(rsie_core.run(self.config, ["inspect"]), before)
        result = self._result(receipt, source_artifact="missing.txt")
        with self.assertRaisesRegex(rsie_core.WorkflowError, "supplied together"):
            host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))

    def test_missing_counts_do_not_imply_zero(self):
        receipt = self._deliver()
        before = rsie_core.run(self.config, ["inspect"])
        result = self._result(receipt)
        del result["corrections"]
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))
        self.assertEqual(rsie_core.run(self.config, ["inspect"]), before)
        result = self._result(receipt, reminders="unknown")
        with self.assertRaisesRegex(rsie_core.WorkflowError, "observed whole number"):
            host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))

    def test_invalid_optional_signal_leaves_no_observation_or_signal(self):
        receipt = self._deliver()
        before = rsie_core.run(self.config, ["inspect"])
        result = self._result(receipt, signal={"id": "signal-1", "kind": "invalid",
                              "diagnosis": "unknown", "observation": "Fixture", "attribution": "unknown"})
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))
        self.assertEqual(rsie_core.run(self.config, ["inspect"]), before)
        self.assertFalse((self.root / "evidence/host-check-1.capture.json").exists())

    def test_capture_commits_valid_observation_and_signal_together(self):
        receipt = self._deliver()
        result = self._result(receipt, signal={"id": "signal-1", "kind": "friction",
                              "diagnosis": "unknown", "observation": "Fixture source mismatch",
                              "attribution": "fixture operator"})
        captured = host.capture(self.config, "evidence/delivery.json", self._write("result.json", result))
        self.assertEqual(captured["signal"]["id"], "signal-1")
        state = rsie_core.run(self.config, ["inspect"])
        self.assertIn("host-check-1", state["observations"])
        self.assertIn("signal-1", state["signals"])

    def test_delivery_contains_exact_selected_bodies_and_context(self):
        receipt = self._deliver()
        activation = rsie_core.run(self.config, ["activation"])
        self.assertEqual(receipt["methods"], activation["methods"])
        self.assertEqual(receipt["agent_id"], "host-test")
        self.assertEqual(receipt["host"], "codex")
        self.assertEqual(receipt["task_id"], "task-1")
        self.assertEqual(receipt["project"], "project-1")
        self.assertIn("current_context", receipt)
        self.assertEqual(json.loads((self.root / "evidence/delivery.json").read_text(encoding="utf8")), receipt)

    def test_capture_rejects_wrong_host_before_recording(self):
        receipt = self._deliver()
        result = self._write("result.json", {"delivery_sha256": receipt["receipt_sha256"], "agent_id": "host-test", "host": "claude-code", "surface": "text", "task_id": "task-1", "project": "project-1", "method_step": "Applied selected method", "visible_output": "Checked source", "source_before_judgment": "success", "source_available": True})
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", result)
        self.assertEqual(rsie_core.run(self.config, ["inspect"]).get("observations", {}), {})

    def test_capture_records_attributed_activation_check(self):
        receipt = self._deliver()
        versions = {kind: {"id": method["id"], "sha256": method["sha256"]} for kind, method in receipt["methods"].items()}
        result = self._write("result.json", {"delivery_sha256": receipt["receipt_sha256"], "agent_id": "host-test", "host": "codex", "surface": "text", "task_id": "task-1", "project": "project-1", "observation_id": "host-check-1", "method_versions": versions, "method_step": "Applied source-first check to example", "visible_output": "Source read and claim checked", "source_before_judgment": "success", "source_available": True, "corrections": 0, "reminders": 0})
        captured = host.capture(self.config, "evidence/delivery.json", result)
        self.assertEqual(captured["observation"]["phase"], "activation-check")
        self.assertEqual(captured["observation"]["host"], "codex")
        self.assertFalse(captured["measurement_eligible"])

    def test_capture_rejects_changed_task_context(self):
        receipt = self._deliver()
        result = self._write("result.json", self._result(receipt))
        self._write("revise.json", {"authority": "Operator", "note": "scope correction", "constraints": ["new constraint"]})
        rsie_core.run(self.config, ["task-revise", "task-1", "--file", "revise.json"])
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", result)

    def test_capture_rejects_path_shaped_observation_id_without_writing(self):
        receipt = self._deliver()
        result = self._write("result.json", self._result(receipt, observation_id="../escape"))
        with self.assertRaises(rsie_core.WorkflowError):
            host.capture(self.config, "evidence/delivery.json", result)
        self.assertFalse((self.root / "escape.capture.json").exists())
        self.assertFalse((self.root / "evidence/escape.capture.json").exists())


if __name__ == "__main__":
    unittest.main()
