"""Onboarding acceptance checks at the CLI and existing public engine seams."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.namespace = self.base / "agents"
        self.seed = ROOT / "examples" / "methods.json"

    def command(self, script, *args):
        return subprocess.run([sys.executable, "-B", str(ROOT / script), *map(str, args)],
                              cwd=self.base, capture_output=True, text=True)

    def onboard(self, agent="agent-a", seed=None, host="codex"):
        return self.command("onboard.py", "--root", self.namespace, "--agent-id", agent,
                            "--methods", seed or self.seed, "--host", host)

    def snapshot(self):
        return {str(p.relative_to(self.namespace)): p.read_bytes() for p in self.namespace.rglob("*") if p.is_file()}

    def core(self, workspace, *args):
        result = self.command("cli.py", "--config", workspace / "config.json", *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)["result"]

    def test_onboard_from_other_cwd_and_move_workspace_preserves_seed_and_contract(self):
        result = self.onboard()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        workspace = self.namespace / "agent-a"
        self.assertEqual((workspace / "methods.json").read_bytes(), self.seed.read_bytes())
        contract = json.loads((workspace / "host-contract.json").read_text())
        self.assertEqual(contract["schema"], "rsie-host-contract-v1")
        self.assertEqual(contract["capability"], "instruction-followed/manual")
        self.assertFalse(contract["automatic_activation_verified"])
        self.assertFalse(contract["voice_verified"])
        relocated = self.base / "moved-agent"
        shutil.move(workspace, relocated)
        check = self.command("cli.py", "--config", relocated / contract["config"], "activation")
        self.assertEqual(check.returncode, 0, check.stdout)
        activation = json.loads(check.stdout)["result"]
        self.assertEqual(activation["agent_id"], "agent-a")
        self.assertEqual(contract["initial_methods"], activation["methods"])
        self.assertTrue((relocated / "evidence").is_dir())

    def test_existing_path_and_identity_collisions_refuse_without_changes(self):
        self.assertEqual(self.onboard().returncode, 0)
        before = self.snapshot()
        for identity in ("agent-a", "AGENT-A"):
            result = self.onboard(identity)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn("collision", json.loads(result.stdout)["error"].lower())
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(sorted(p.name for p in self.namespace.iterdir()), ["agent-a"])
        (self.namespace / "agent-a").rename(self.namespace / "renamed")
        before = self.snapshot()
        self.assertEqual(self.onboard().returncode, 1)
        self.assertEqual(self.snapshot(), before)
        (self.namespace / "occupied").write_text("preserve me")
        before = self.snapshot()
        self.assertEqual(self.onboard("occupied").returncode, 1)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_seed_and_identifiers_leave_no_workspace(self):
        bad = self.base / "bad.json"
        for contents in ("{", "{}", '[]', '{"methods":[{}],"accepted":{"working":"x","improvement":"y"},"authority":"test"}'):
            bad.write_text(contents)
            result = self.onboard(seed=bad)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertFalse(self.namespace.exists())
        seed = json.loads(self.seed.read_text())
        seed["methods"][0]["sha256"] = "0" * 64
        bad.write_text(json.dumps(seed))
        self.assertEqual(self.onboard(seed=bad).returncode, 1)
        self.assertFalse(self.namespace.exists())
        for agent, host in (("../escape", "codex"), ("CON", "codex"), ("agent-a", "../host")):
            self.assertEqual(self.onboard(agent, host=host).returncode, 1)
            self.assertFalse(self.namespace.exists())
        self.namespace.write_text("existing file")
        self.assertEqual(self.onboard().returncode, 1)
        self.assertEqual(self.namespace.read_text(), "existing file")

    def test_agent_changes_and_delivery_preserve_other_agent_and_source_boundaries(self):
        for identity in ("agent-a", "agent-b"):
            result = self.onboard(identity, host="custom-host")
            self.assertEqual(result.returncode, 0, result.stdout)
        a, b = self.namespace / "agent-a", self.namespace / "agent-b"
        before_b = {str(p.relative_to(b)): p.read_bytes() for p in b.rglob("*") if p.is_file()}
        self.core(a, "freeze", "--authority", "fixture", "--note", "isolation check")
        methods = self.core(a, "activation")["methods"]
        self.core(a, "rollback", methods["working"]["id"], "--authority", "fixture", "--note", "same accepted version")
        task = {"id": "t1", "owner": "fixture", "outcome": "deliver task", "acceptance": "exact versions",
                "resume_action": "read source", "next_action": "read source", "environment": "local",
                "route": "manual", "authority": "fixture", "register_ref": "project-1",
                "constraints": ["never rewrite source"], "remaining": ["apply method"]}
        (a / "task.json").write_text(json.dumps(task))
        self.core(a, "task-create", "--file", "task.json")
        contract = json.loads((a / "host-contract.json").read_text())
        arguments = [x.replace("{workspace}", str(a)).replace("{task_id}", "t1")
                     .replace("{register_ref}", "project-1").replace("{new_receipt}", "delivery")
                     for x in contract["delivery"]["arguments"]]
        delivered = self.command(contract["delivery"]["entrypoint"], *arguments)
        self.assertEqual(delivered.returncode, 0, delivered.stdout + delivered.stderr)
        receipt = json.loads((a / "evidence" / "delivery.json").read_text())
        self.assertEqual(receipt["methods"], self.core(a, "activation")["methods"])
        self.assertEqual(receipt["task"]["constraints"], ["never rewrite source"])
        self.assertEqual(receipt["agent_id"], "agent-a")
        self.assertEqual(receipt["host"], "custom-host")
        for project, output in (("wrong-project", "evidence/wrong.json"), ("project-1", "../escape.json")):
            refusal = self.command("host.py", "--config", a / "config.json", "deliver", "--host", "custom-host",
                                   "--task", "t1", "--project", project, "--output", output)
            self.assertEqual(refusal.returncode, 1, refusal.stdout)
        self.assertFalse((self.namespace / "escape.json").exists())
        self.assertEqual(before_b, {str(p.relative_to(b)): p.read_bytes() for p in b.rglob("*") if p.is_file()})
        self.assertFalse(self.core(b, "doctor")["frozen"])
        self.assertEqual((a / "methods.json").read_bytes(), self.seed.read_bytes())


if __name__ == "__main__":
    unittest.main()
