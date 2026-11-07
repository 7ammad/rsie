"""Public command seam regressions for the portable RSIE workflow."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import rsie_core as core


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf8")
    return path


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.seed = {"authority": "fixture import", "accepted": {"working": "w1", "improvement": "i1"},
                     "provenance": {"source": "fixture"}, "methods": []}
        for mid, kind in (("w1", "working"), ("i1", "improvement"), ("old", "working")):
            body = dict(id=mid, kind=kind, owner="fixture", applicability="test", retention_reason="baseline",
                        provenance="original body", steps=["Read source"], boundaries=["No unreviewed claim"])
            self.seed["methods"].append({"body": body, "sha256": core.digest(body),
                                          "accepted_before": mid != "old"})
        write(self.root / "methods.json", self.seed)
        self.a = self.config("a", "agent-a")
        self.b = self.config("b", "agent-b")

    def config(self, folder, aid):
        return write(self.root / folder / "config.json", dict(agent_id=aid, state_path="state.json",
                     evidence_dir="evidence", methods_path="../methods.json", measurement_hosts=["test-host"]))

    def run_a(self, *args):
        return core.run(self.a, list(args))

    def spec(self, name, value):
        return write(self.root / "a" / name, value)

    def propose(self):
        candidate = dict(self.seed["methods"][1]["body"], id="i2", steps=["Read source", "Check exception"])
        proposal = dict(id="p1", target="improvement", surface="improvement-method", agenda="test",
                        authority="fixture", rationale="test", expected_benefit="fewer errors", cost="bounded",
                        feedback="review", limitation="fixture only", proposer="proposer", alternatives=["keep i1"],
                        candidate=candidate)
        self.spec("source.txt", "reviewed source")
        proposal = self.trace_fixture(proposal)
        self.spec("proposal.json", proposal)
        self.run_a("propose", "--file", "proposal.json")
        self.spec("source.txt", "reviewed source")
        self.run_a("proposal-read", "p1", "--path", "source.txt", "--note", "read")
        return candidate

    def trace_fixture(self, proposal):
        import experience
        if not hasattr(self, "protocol"):
            self.freeze_observation_protocol()
        observations = self.run_a("inspect").get("observations", {})
        if not observations:
            for i in range(3):
                self.integrated_observe("prospective-baseline-" + str(i), "baseline")
        episode = dict(id="core-" + proposal["id"], outcome="fixture comparison", experience_kind="friction",
            observation="fixture defect", hypothesis="fixture candidate addresses defect", authority="fixture", owner="fixture",
            budget=self.protocol["budget"], stop="two cycles", sources=[dict(path="source.txt", anchor="reviewed source", purpose="fixture evidence")],
            checks=[dict(question="Defect improves?", evidence_kind="mechanical", acceptance="known defect passes")],
            alternatives=[dict(id="keep-current", applicability="all tasks", tradeoff="fixture defect remains")])
        self.spec(proposal["id"] + ".episode.json", episode)
        packet = experience.packet(self.a, proposal["id"] + ".episode.json")["packet"]
        methods = self.run_a("load")
        proposal["lineage"] = dict(protocol_id=self.protocol["id"], protocol_sha256=self.protocol["sha256"],
            experience_packet=packet, signal_ids=[], observation_ids=[], diagnosis="unknown", intervention="investigate",
            prediction=dict(defect="fixture-defect", metric="corrections", direction="lower", expected="fewer fixture corrections", case_ids=["d0"]),
            acceptance_checks=["known defect passes"], budget=self.protocol["budget"],
            rollback={"id": methods[proposal["target"]]["id"], "sha256": methods[proposal["target"]]["sha256"]})
        return proposal

    def decision(self, candidate, **changes):
        sha = core.digest(candidate)
        comparison = dict(proposal="p1", candidate_sha256=sha, based_on={"working": "w1", "improvement": "i1"},
                          reviewer="reviewer", cases=[dict(id=f"d{i}", role="development", current="fail" if i == 0 else "pass",
                                                          candidate="pass", evidence="fixture") for i in range(3)] +
                          [dict(id="held", role="held-back", current="pass", candidate="pass", evidence="fixture")],
                          hard_blockers=[], budget_met=True)
        self.spec("comparison.json", comparison)
        p = self.run_a("methods")["proposals"]["p1"]
        comparison.update(protocol_id=self.protocol["id"], protocol_sha256=self.protocol["sha256"], improver=p["lineage"]["supplied_improver"])
        baseline = {k: {"id": m["id"], "sha256": m["sha256"]} for k, m in self.protocol["methods"].items()}
        tested = {**baseline, p["target"]: {"id": candidate["id"], "sha256": sha}}
        for case in comparison["cases"]:
            input_path = self.spec(case["id"] + ".input.json", dict(case=case["id"]))
            case.update(defect="fixture-defect", input=dict(path=str(input_path), sha256=hashlib.sha256(input_path.read_bytes()).hexdigest()),
                        tools=["fixture-local-reader"], budget=self.protocol["budget"])
            for side, versions, result in (("baseline", baseline, case["current"]), ("candidate", tested, case["candidate"])):
                output = self.spec(case["id"] + "." + side + ".output.json", dict(fixture="checked"))
                artifact = self.spec(case["id"] + "." + side + ".report.json", dict(case_id=case["id"], input_sha256=case["input"]["sha256"],
                    methods=versions, tools=case["tools"], budget=case["budget"], budget_met=True, outcome=result, hard_failures=[],
                    output=dict(path=str(output), sha256=hashlib.sha256(output.read_bytes()).hexdigest())))
                case[side + "_artifact"] = dict(path=str(artifact), sha256=hashlib.sha256(artifact.read_bytes()).hexdigest())
        self.spec("comparison.json", comparison)
        if not p.get("evaluation"):
            self.run_a("proposal-evaluate", "p1", "--file", "comparison.json")
        self.spec("approval.md", f"Approved p1 candidate {sha}")
        decision = dict(authority="explicit test approval", actor="owner", scope="local-procedure", rationale="fixture",
                        reviewer="reviewer", comparison="comparison.json",
                        approval=dict(by="Operator", reference="fixture approval", path="approval.md"))
        decision.update(changes)
        self.spec("decision.json", decision)
        return decision

    def observe(self, oid, phase, marker, proposal=None, host="test-host", source_before_judgment="success"):
        spec = dict(id=oid, task=oid, surface="text", phase=phase, marker=marker, evidence="source.txt",
                    source_available=True, source_before_judgment=source_before_judgment, corrections=0, reminders=0,
                    host=host, project="project-1", proposal=proposal)
        self.spec("observation.json", spec)
        return self.run_a("observe-record", "--file", "observation.json")

    def freeze_observation_protocol(self):
        self.spec("protocol.json", dict(id="fixture-protocol", version=1, task_family="source-review",
                  eligible_hosts=["test-host"], eligible_surfaces=["text"], authority="fixture",
                  budget="Equal local fixture budget", metric_definitions={key: "observed per task or unknown"
                      for key in ("source_compliance", "corrections", "reminders", "task_success", "wall_minutes", "review_minutes", "usage")}))
        self.protocol = self.run_a("protocol-freeze", "--file", "protocol.json")

    def integrated_observe(self, oid, phase, proposal=None, source_before_judgment="success"):
        import host as adapter
        binding = dict(protocol_id=self.protocol["id"], protocol_sha256=self.protocol["sha256"],
                       purpose="ordinary-work", work_type="source-review", host="test-host", surface="text", phase=phase)
        if proposal:
            binding["proposal"] = proposal
        self.spec("task.json", dict(id=oid, owner="fixture", outcome="source review", acceptance="checked",
            resume_action="return", next_action="review", environment="local", route="manual", authority="fixture",
            register_ref="project-1", constraints=["read source"], remaining=["capture"], measurement=binding))
        self.run_a("task-create", "--file", "task.json")
        self.run_a("task-brief", oid)
        self.run_a("task-start", oid)
        receipt = adapter.deliver(self.a, "test-host", oid, "project-1", f"evidence/{oid}.delivery.json")
        source = self.root / "a/source.txt"
        result = dict(delivery_sha256=receipt["receipt_sha256"], agent_id="agent-a", host="test-host",
            surface="text", task_id=oid, project="project-1", observation_id=oid,
            method_versions={k: {"id": m["id"], "sha256": m["sha256"]} for k, m in receipt["methods"].items()},
            phase=phase, protocol_id=self.protocol["id"], protocol_sha256=self.protocol["sha256"],
            source_artifact=str(source), source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
            source_before_judgment=source_before_judgment, source_available=True, corrections=int(phase == "baseline"), reminders=0,
            experience_disposition="success", task_success=True, method_step="read source", visible_output="reviewed", signals=[])
        if phase == "baseline":
            result["signals"].append(dict(id=oid+"-correction", kind="correction", diagnosis="not-followed",
                observation="source check required a correction", observation_id=oid, attribution="fixture",
                source=str(source), source_sha256=result["source_sha256"]))
        if proposal:
            result["proposal"] = proposal
        path = self.spec(f"{oid}.result.json", result)
        captured = adapter.capture(self.a, f"evidence/{oid}.delivery.json", path)
        self.run_a("task-complete", oid, "--note", "fixture source checked")
        return captured

    def test_init_requires_explicit_seed_and_preserves_original_hashes(self):
        with self.assertRaisesRegex(core.WorkflowError, "not initialized"):
            self.run_a("activation")
        result = self.run_a("init")
        self.assertEqual(result["agent_id"], "agent-a")
        loaded = self.run_a("activation")
        self.assertEqual(loaded["methods"]["working"]["body"], self.seed["methods"][0]["body"])
        self.assertEqual(loaded["methods"]["working"]["sha256"], self.seed["methods"][0]["sha256"])
        self.assertEqual(self.run_a("inspect")["seed_provenance"], {"source": "fixture"})
        with self.assertRaisesRegex(core.WorkflowError, "already initialized"):
            self.run_a("init")

    def test_bad_seed_hash_and_identity_mismatch_do_not_rewrite_state(self):
        seed = json.loads((self.root / "methods.json").read_text())
        seed["methods"][0]["sha256"] = "bad"
        write(self.root / "methods.json", seed)
        with self.assertRaisesRegex(core.WorkflowError, "hash mismatch"):
            self.run_a("init")
        self.assertFalse((self.root / "a" / "state.json").exists())
        write(self.root / "methods.json", self.seed)
        self.run_a("init")
        b = self.config("a", "agent-b")
        before = (self.root / "a" / "state.json").read_bytes()
        with self.assertRaisesRegex(core.WorkflowError, "identity mismatch"):
            core.run(b, ["methods"])
        self.assertEqual(before, (self.root / "a" / "state.json").read_bytes())

    def test_task_context_source_freshness_and_agent_isolation(self):
        self.run_a("init")
        core.run(self.b, ["init"])
        b_before = (self.root / "b" / "state.json").read_bytes()
        task = dict(id="t1", owner="owner", outcome="assess source", acceptance="source checked",
                    resume_action="resume", next_action="read", environment="local", route="files",
                    authority="fixture", register_ref="project-1", constraints=["cite source"], remaining=["read"])
        self.spec("task.json", task)
        self.run_a("task-create", "--file", "task.json")
        shown = self.run_a("task-show", "t1")
        self.assertEqual(shown["effective_context"]["constraints"][0]["rules"], ["cite source"])
        self.run_a("task-brief", "t1")
        self.run_a("task-start", "t1")
        evidence = self.spec("source.txt", "original")
        self.run_a("task-read", "t1", "--path", "source.txt", "--note", "read")
        evidence.write_text("changed", encoding="utf8")
        with self.assertRaisesRegex(core.WorkflowError, "changed since read"):
            self.run_a("task-complete", "t1", "--note", "done")
        self.run_a("task-read", "t1", "--path", "source.txt", "--note", "read again")
        self.assertEqual(self.run_a("task-complete", "t1", "--note", "done")["completed"], "t1")
        self.assertEqual(b_before, (self.root / "b" / "state.json").read_bytes())

    def test_freeze_rollback_and_unknown_hosts_never_count(self):
        self.run_a("init")
        self.spec("source.txt", "evidence")
        mark = self.run_a("activation")["marker"]
        self.run_a("freeze", "--authority", "Operator", "--note", "pause")
        self.assertTrue(self.run_a("doctor")["frozen"])
        self.run_a("rollback", "w1", "--authority", "Operator", "--note", "restore")
        with self.assertRaisesRegex(core.WorkflowError, "previously accepted"):
            self.run_a("rollback", "old", "--authority", "Operator", "--note", "no")
        observation = dict(id="o1", task="t1", surface="text", phase="activation-check", marker=mark,
                           evidence="source.txt", source_available=True, source_before_judgment="unknown",
                           corrections=0, reminders=0, host="generic", project="project-1")
        self.spec("observation.json", observation)
        record = self.run_a("observe-record", "--file", "observation.json")
        self.assertFalse(record["measurement_eligible"])
        self.assertEqual(record["agent_id"], "agent-a")

    def test_cli_envelope_from_other_working_directory(self):
        source = Path(core.__file__).resolve().parent
        relocated = self.root / "relocated"
        relocated.mkdir()
        for name in ("rsie_core.py", "cli.py"):
            shutil.copy2(source / name, relocated / name)
        config = write(relocated / "profile" / "config.json", dict(agent_id="elsewhere", state_path="state.json",
                       evidence_dir="evidence", methods_path="../../methods.json"))
        result = subprocess.run([sys.executable, str(relocated / "cli.py"), "--config", str(config), "init"],
                                cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertTrue(json.loads(result.stdout)["ok"])
        result = subprocess.run([sys.executable, str(relocated / "cli.py"), "--config", str(config), "activation"],
                                cwd=self.root / "a", text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout)["result"]["agent_id"], "elsewhere")

    def test_adoption_requires_separate_exact_approval_and_comparison(self):
        self.run_a("init")
        candidate = self.propose()
        self.decision(candidate, reviewer="proposer")
        with self.assertRaisesRegex(core.WorkflowError, "Reviewer must differ"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.decision(candidate, approval=dict(by="someone else", reference="fixture", path="approval.md"))
        with self.assertRaisesRegex(core.WorkflowError, "Approval must be by Operator"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.decision(candidate)
        self.spec("approval.md", "Approval for p1 with wrong hash")
        with self.assertRaisesRegex(core.WorkflowError, "candidate sha256"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.decision(candidate)
        self.spec("source.txt", "changed after read")
        with self.assertRaisesRegex(core.WorkflowError, "changed since read"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.run_a("proposal-read", "p1", "--path", "source.txt", "--note", "read again")
        with self.assertRaisesRegex(core.WorkflowError, "changed since read"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.spec("source.txt", "reviewed source")
        self.run_a("proposal-read", "p1", "--path", "source.txt", "--note", "original fixture bytes restored")
        self.assertEqual(self.run_a("adopt", "p1", "--file", "decision.json")["accepted"]["improvement"], "i2")

    def test_verdict_excludes_unknown_host_and_unknown_outcome(self):
        self.run_a("init")
        self.freeze_observation_protocol()
        candidate = self.propose()
        before = self.run_a("activation")["marker"]
        self.decision(candidate)
        self.run_a("adopt", "p1", "--file", "decision.json")
        after = self.run_a("activation")["marker"]
        for i in range(5):
            self.observe(f"u{i}", "post-adoption", after, "p1", host="unlisted")
        self.spec("verdict.json", dict(verdict="retained", rationale="fixture", authority="fixture"))
        with self.assertRaisesRegex(core.WorkflowError, "have 0 and 3"):
            self.run_a("verdict", "p1", "--file", "verdict.json")
        for i in range(4):
            self.integrated_observe(f"a{i}", "post-adoption", "p1")
        self.integrated_observe("a4", "post-adoption", "p1", source_before_judgment="unknown")
        with self.assertRaisesRegex(core.WorkflowError, "unknown"):
            self.run_a("verdict", "p1", "--file", "verdict.json")
        self.assertEqual(self.run_a("inspect")["proposals"]["p1"]["status"], "adopted")

    def test_proposal_refuses_stale_loaded_methods_inside_transaction(self):
        self.run_a("init")
        current = self.run_a("load")
        candidate = dict(self.seed["methods"][1]["body"], id="i2", steps=["Read source", "Check exception"])
        spec = dict(id="p1", target="improvement", surface="improvement-method", agenda="test",
                    authority="fixture", rationale="test", expected_benefit="fewer errors", cost="bounded",
                    feedback="review", limitation="fixture only", proposer="proposer", alternatives=["keep i1"],
                    candidate=candidate, rsie={"loaded": {kind: {"id": m["id"], "sha256": m["sha256"]}
                                                          for kind, m in current.items()}})
        spec["rsie"]["loaded"]["working"]["sha256"] = "stale"
        self.spec("proposal.json", spec)
        with self.assertRaisesRegex(core.WorkflowError, "stale or mismatched"):
            self.run_a("propose", "--file", "proposal.json")
        self.assertEqual(self.run_a("inspect")["proposals"], {})
        spec["rsie"]["loaded"]["working"]["sha256"] = current["working"]["sha256"]
        self.spec("proposal.json", spec)
        self.assertEqual(self.run_a("propose", "--file", "proposal.json")["id"], "p1")

    def test_adoption_rechecks_original_experience_sources(self):
        self.run_a("init")
        candidate = self.propose()
        # Prepare a new source-backed proposal through the public command seam.
        source = self.spec("original.txt", "original evidence")
        proposal = json.loads((self.root / "a" / "proposal.json").read_text())
        proposal["id"] = "p2"
        proposal["rsie"] = {"agent_id": "agent-a", "loaded": self.run_a("load"),
                            "source_receipts": [{"path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                                                 "purpose": "original decision source"}]}
        proposal = self.trace_fixture(proposal)
        self.spec("proposal2.json", proposal)
        self.run_a("propose", "--file", "proposal2.json")
        self.run_a("proposal-read", "p2", "--path", "source.txt", "--note", "read")
        self.decision(candidate)
        comparison = json.loads((self.root / "a" / "comparison.json").read_text())
        comparison["proposal"] = "p2"
        self.spec("comparison.json", comparison)
        self.run_a("proposal-evaluate", "p2", "--file", "comparison.json")
        self.spec("approval.md", f"Approved p2 candidate {core.digest(candidate)}")
        before = (self.root / "a" / "state.json").read_bytes()
        source.write_text("changed evidence", encoding="utf8")
        with self.assertRaisesRegex(core.WorkflowError, "Experience source changed"):
            self.run_a("adopt", "p2", "--file", "decision.json")
        self.assertEqual(before, (self.root / "a" / "state.json").read_bytes())

    def test_adoption_refuses_corrupt_accepted_method(self):
        self.run_a("init")
        candidate = self.propose()
        self.decision(candidate)
        path = self.root / "a" / "state.json"
        state = json.loads(path.read_text())
        state["methods"]["w1"]["body"]["steps"] = ["corrupted"]
        write(path, state)
        before = path.read_bytes()
        with self.assertRaisesRegex(core.WorkflowError, "Method integrity failure"):
            self.run_a("adopt", "p1", "--file", "decision.json")
        self.assertEqual(before, path.read_bytes())

    def test_retained_verdict_requires_fresh_observation_evidence(self):
        self.run_a("init")
        self.freeze_observation_protocol()
        candidate = self.propose()
        before_marker = self.run_a("activation")["marker"]
        self.decision(candidate)
        self.run_a("adopt", "p1", "--file", "decision.json")
        after_marker = self.run_a("activation")["marker"]
        for i in range(5):
            self.integrated_observe(f"a{i}", "post-adoption", "p1")
        self.spec("verdict.json", dict(verdict="retained", rationale="fixture", authority="fixture"))
        before = (self.root / "a" / "state.json").read_bytes()
        self.spec("source.txt", "changed observation evidence")
        with self.assertRaisesRegex(core.WorkflowError, "changed since read"):
            self.run_a("verdict", "p1", "--file", "verdict.json")
        self.assertEqual(before, (self.root / "a" / "state.json").read_bytes())
        self.spec("source.txt", "reviewed source")
        self.assertEqual(self.run_a("verdict", "p1", "--file", "verdict.json")["verdict"], "retained")

    def test_cli_reports_missing_config_as_json_error(self):
        cli = Path(core.__file__).with_name("cli.py")
        result = subprocess.run([sys.executable, str(cli), "--config", str(self.root / "missing.json"), "activation"],
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 1)
        self.assertFalse(json.loads(result.stdout)["ok"])
        self.assertEqual(result.stderr, "")

    def test_host_capture_is_atomic_and_checks_current_context(self):
        self.run_a("init")
        spec = dict(id="t1", owner="owner", outcome="assess", acceptance="checked", resume_action="resume",
                    next_action="read", environment="local", route="files", authority="fixture",
                    register_ref="project-1", constraints=["cite source"], remaining=["read"])
        self.spec("task.json", spec)
        self.run_a("task-create", "--file", "task.json")
        task = self.run_a("task-show", "t1")
        active = self.run_a("activation")
        delivery = dict(schema="rsie-host-delivery-v1", agent_id="agent-a", host="test-host", surface="text",
                        task_id="t1", project="project-1", marker=active["marker"], accepted=active["accepted"],
                        methods=active["methods"], task=task["task"], current_context=task["effective_context"])
        delivery["receipt_sha256"] = hashlib.sha256(json.dumps(delivery, sort_keys=True, ensure_ascii=False,
                                                               separators=(",", ":")).encode()).hexdigest()
        self.spec("source.txt", "observed result")
        observation = dict(id="o1", agent_id="agent-a", task="t1", host="test-host", surface="text", project="project-1",
                           phase="activation-check", marker=active["marker"], evidence="source.txt", source_available=True,
                           source_before_judgment="success", corrections=0, reminders=0)
        signal = dict(id="s1", agent_id="agent-a", task="t1", host="test-host", surface="text", project="project-1",
                      marker=active["marker"], source="source.txt", observation="friction", attribution="test",
                      kind="invalid", diagnosis="unknown")
        payload = dict(observation=observation, signal=signal, delivery=delivery)
        self.spec("capture.json", payload)
        before = (self.root / "a" / "state.json").read_bytes()
        with self.assertRaisesRegex(core.WorkflowError, "kind must be"):
            self.run_a("host-capture", "--file", "capture.json")
        self.assertEqual(before, (self.root / "a" / "state.json").read_bytes())
        signal["kind"] = "friction"
        observation["host"] = "other-host"
        self.spec("capture.json", payload)
        with self.assertRaisesRegex(core.WorkflowError, "host mismatch"):
            self.run_a("host-capture", "--file", "capture.json")
        self.assertEqual(before, (self.root / "a" / "state.json").read_bytes())
        observation["host"] = "test-host"
        self.spec("capture.json", payload)
        result = self.run_a("host-capture", "--file", "capture.json")
        self.assertEqual((result["observation"]["id"], result["signal"]["id"]), ("o1", "s1"))


if __name__ == "__main__":
    unittest.main()
