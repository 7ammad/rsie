"""Public behavior checks for the portable evidence-to-proposal adapter."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import experience


class ExperienceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = self.root / "agent.json"
        self.config.write_text(json.dumps({"agent_id": "agent-a", "state_path": "state.json", "evidence_dir": "evidence", "methods_path": "methods.json"}), encoding="utf-8")
        self.source = self.root / "source.md"
        self.source.write_text("Unique finding\nFollow-up context\n", encoding="utf-8")
        self.spec = {
            "id": "case-one", "outcome": "Decide", "experience_kind": "friction",
            "observation": "Repeated cost", "hypothesis": "A checklist helps",
            "authority": "Owner authorized packet", "owner": "Owner", "budget": "One pass",
            "stop": "Stop after check", "sources": [{"path": "source.md", "anchor": "Unique finding", "purpose": "Decision evidence", "lines": 2}],
            "checks": [{"question": "Works?", "evidence_kind": "mechanical", "acceptance": "Passes"}],
            "alternatives": [{"id": "existing", "applicability": "Small work", "tradeoff": "Less evidence"}],
        }
        self.loaded = {"working": {"id": "working-v1", "sha256": "a" * 64}, "improvement": {"id": "improvement-v1", "sha256": "b" * 64}}

    def test_packet_preserves_evidence_and_config_relative_paths_across_cwd(self):
        spec_path = self.root / "spec.json"
        spec_path.write_text(json.dumps(self.spec), encoding="utf-8")
        with patch.object(experience.rsie_core, "run", return_value=self.loaded):
            previous = Path.cwd()
            try:
                os.chdir(self.root.parent)
                result = experience.packet(self.config, "spec.json")
            finally:
                os.chdir(previous)
        packet = json.loads(Path(result["packet"]).read_text(encoding="utf-8"))
        self.assertEqual(packet["agent_id"], "agent-a")
        self.assertEqual(packet["loaded"], self.loaded)
        self.assertEqual(packet["experience"], self.spec)
        self.assertEqual(packet["receipts"][0]["path"], str(self.source))
        self.assertEqual((packet["receipts"][0]["start"], packet["receipts"][0]["end"]), (1, 2))
        self.assertIn("1: Unique finding", Path(result["summary"]).read_text(encoding="utf-8"))

    def init_core(self):
        methods = []
        for kind in ("working", "improvement"):
            methods.append({"id": kind + "-v1", "kind": kind, "owner": "Owner", "applicability": "All tasks",
                            "retention_reason": "Current", "provenance": "Test seed", "steps": ["Do the task"], "boundaries": ["Stay scoped"]})
        (self.root / "methods.json").write_text(json.dumps({"authority": "Owner", "methods": methods,
                    "accepted": {kind: kind + "-v1" for kind in ("working", "improvement")}}), encoding="utf-8")
        experience.rsie_core.run(self.config, ["init"])

    def make_packet(self):
        (self.root / "spec.json").write_text(json.dumps(self.spec), encoding="utf-8")
        return experience.packet(self.config, "spec.json")

    def proposal(self):
        return {"id": "proposal-one", "target": "working", "surface": "workflow", "proposer": "Agent A",
                "agenda": "Improve workflow", "authority": "Owner permits proposal", "rationale": "Observed friction",
                "expected_benefit": "Less friction", "cost": "One review", "feedback": "Compare result",
                "limitation": "One example", "alternatives": ["Keep current"],
                "candidate": {"id": "working-v2", "kind": "working", "owner": "Owner",
                              "applicability": "Some tasks", "retention_reason": "Useful alternative",
                              "provenance": "Derived from working-v1", "steps": ["Use checklist"],
                              "boundaries": ["Stay scoped"]}}

    def test_real_core_export_preserves_provenance_and_records_packet_read(self):
        self.init_core()
        packet = self.make_packet()
        (self.root / "proposal.json").write_text(json.dumps(self.proposal()), encoding="utf-8")
        result = experience.export(self.config, packet["packet"], "proposal.json")
        exported = json.loads(Path(result["export"]).read_text(encoding="utf-8"))
        stored = experience.rsie_core.run(self.config, ["methods"])["proposals"]["proposal-one"]
        self.assertEqual(exported["proposer"], "Agent A")
        self.assertEqual(exported["surface"], "workflow")
        self.assertEqual(exported["rsie"]["agent_id"], "agent-a")
        self.assertEqual(exported["rsie"]["loaded"]["working"]["procedure"]["provenance"], "Test seed")
        self.assertEqual(stored["evidence"][0]["path"], packet["packet"])
        self.assertEqual(stored["evidence"][0]["agent_id"], "agent-a")
        self.assertEqual(result["qualification"], "legacy-unqualified")

    def test_export_refuses_mismatched_lineage_packet_before_writing(self):
        self.init_core()
        packet = self.make_packet()
        proposal = self.proposal()
        (self.root / 'another.packet.json').write_text('{}', encoding='utf8')
        proposal['lineage'] = {'experience_packet': 'another.packet.json'}
        (self.root / 'proposal.json').write_text(json.dumps(proposal), encoding='utf8')
        with self.assertRaisesRegex(ValueError, 'exported experience packet'):
            experience.export(self.config, packet['packet'], 'proposal.json')
        self.assertFalse((self.root / 'evidence/proposal-one.export.json').exists())

    def test_changed_source_and_method_hash_rejected_before_export(self):
        self.init_core()
        packet = self.make_packet()
        (self.root / "proposal.json").write_text(json.dumps(self.proposal()), encoding="utf-8")
        self.source.write_text("Changed evidence", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Source changed"):
            experience.export(self.config, packet["packet"], "proposal.json")
        self.assertFalse((self.root / "evidence" / "proposal-one.export.json").exists())
        self.assertEqual(experience.rsie_core.run(self.config, ["methods"])["proposals"], {})
        self.source.write_text("Unique finding\nFollow-up context\n", encoding="utf-8")
        record = json.loads(Path(packet["packet"]).read_text(encoding="utf-8"))
        record["loaded"]["working"]["sha256"] = "0" * 64
        Path(packet["packet"]).write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Methods changed"):
            experience.export(self.config, packet["packet"], "proposal.json")
        self.assertFalse((self.root / "evidence" / "proposal-one.export.json").exists())

    def test_wrong_agent_and_invalid_output_rejected_without_core_proposal(self):
        self.init_core()
        packet = self.make_packet()
        other = self.root / "other.json"
        other.write_text(json.dumps({"agent_id": "agent-b", "state_path": "other-state.json", "evidence_dir": "other-evidence", "methods_path": "methods.json"}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            experience.verify(other, packet["packet"])
        proposal = self.proposal()
        proposal["id"] = "../escape"
        (self.root / "proposal.json").write_text(json.dumps(proposal), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid proposal ID"):
            experience.export(self.config, packet["packet"], "proposal.json")
        self.assertEqual(experience.rsie_core.run(self.config, ["methods"])["proposals"], {})

    def test_no_clobber_and_surface_proposer_controls(self):
        self.init_core()
        packet = self.make_packet()
        proposal = self.proposal()
        (self.root / "proposal.json").write_text(json.dumps(proposal), encoding="utf-8")
        output = self.root / "evidence" / "proposal-one.export.json"
        output.write_text("do not overwrite", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Export already exists"):
            experience.export(self.config, packet["packet"], "proposal.json")
        self.assertEqual(output.read_text(encoding="utf-8"), "do not overwrite")
        output.unlink()
        proposal["proposer"] = " "
        (self.root / "proposal.json").write_text(json.dumps(proposal), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Required text: proposer"):
            experience.export(self.config, packet["packet"], "proposal.json")
        proposal["proposer"] = "Agent A"
        proposal["target"] = "improvement"
        (self.root / "proposal.json").write_text(json.dumps(proposal), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Improver changes"):
            experience.export(self.config, packet["packet"], "proposal.json")
        self.assertFalse(output.exists())

    def test_ambiguous_anchor_and_episode_traversal_rejected(self):
        self.init_core()
        self.source.write_text("Unique finding\nUnique finding\n", encoding="utf-8")
        (self.root / "spec.json").write_text(json.dumps(self.spec), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "exactly one line"):
            experience.packet(self.config, "spec.json")
        self.spec["id"] = "../escape"
        (self.root / "spec.json").write_text(json.dumps(self.spec), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid episode ID"):
            experience.packet(self.config, "spec.json")
        self.assertFalse((self.root / "escape.packet.json").exists())

    def test_existing_packet_does_not_clobber_either_output(self):
        self.init_core()
        first = self.make_packet()
        with self.assertRaisesRegex(ValueError, "Packet already exists"):
            self.make_packet()
        self.assertEqual(json.loads(Path(first["packet"]).read_text(encoding="utf-8"))["agent_id"], "agent-a")

    def test_verify_rejects_tampered_consumed_method_body(self):
        self.init_core()
        packet = self.make_packet()
        path = Path(packet["packet"])
        record = json.loads(path.read_text())
        record["loaded"]["working"]["procedure"]["steps"] = ["invented procedure"]
        path.write_text(json.dumps(record), encoding="utf8")
        with self.assertRaisesRegex(ValueError, "Consumed method body"):
            experience.verify(self.config, path)


if __name__ == "__main__":
    unittest.main()
