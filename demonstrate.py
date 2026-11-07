"""Run the documented control flow in a NEW isolated directory; all judgments are fixtures."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        stream.write(value if isinstance(value, str) else json.dumps(value, indent=2))


def demonstrate(output):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=False)
    source = Path(__file__).resolve().parent
    bundle = output / "relocated-engine"
    bundle.mkdir()
    for name in ("rsie_core.py", "cli.py", "experience.py", "host.py"):
        shutil.copy2(source / name, bundle / name)
    elsewhere = output / "unrelated-cwd"
    elsewhere.mkdir()
    journal = []
    configs = {}
    for agent in ("agent-a", "agent-b"):
        base = output / "profiles" / agent
        configs[agent] = base / "config.json"
        write(configs[agent], {"agent_id": agent, "state_path": "state.json",
                              "evidence_dir": "evidence", "methods_path": "methods.json"})
        shutil.copy2(source / "examples" / "methods.json", base / "methods.json")

    def command(agent, *args, program="cli.py", cwd=elsewhere, succeeds=True):
        argv = [sys.executable, "-B", str(bundle / program), "--config", str(configs[agent]), *args]
        run = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, encoding="utf-8")
        result = json.loads(run.stdout)
        journal.append({"argv": argv, "cwd": str(cwd), "exit_code": run.returncode, "response": result})
        if (run.returncode == 0 and result.get("ok") is True) != succeeds:
            raise RuntimeError(f"Unexpected command result: {args}: {result}; {run.stderr}")
        return result.get("result", result)

    for agent in configs:
        command(agent, "init", cwd=configs[agent].parent)
    bpath = configs["agent-b"].parent / "state.json"
    b_before = bpath.read_bytes()
    base = configs["agent-a"].parent
    selected = command("agent-a", "activation")
    write(base / "source.md", "Fixture evidence: local source was read before the fixture conclusion.\n")
    task = {"id": "fixture-task", "owner": "fixture operator", "outcome": "Exercise isolated commands",
            "acceptance": "Task evidence and controls persist while B is unchanged", "resume_action": "Return fixture report",
            "next_action": "Read fixture source", "environment": "isolated CLI", "route": "local standard library",
            "authority": "V2 build demonstration only", "register_ref": "fixture-project",
            "constraints": ["Fixture only; never ordinary work"], "remaining": ["Run commands"]}
    write(base / "task.json", task)
    command("agent-a", "task-create", "--file", "task.json")
    command("agent-a", "task-brief", "fixture-task")
    command("agent-a", "task-start", "fixture-task")
    command("agent-a", "task-read", "fixture-task", "--path", "source.md", "--note", "Fixture source consumed")
    command("agent-a", "task-complete", "fixture-task", "--note", "Fixture acceptance met")
    protocol_spec = {"id": "synthetic-protocol-v1", "version": 1, "task_family": "synthetic-source-review",
        "eligible_hosts": ["fixture-host"], "eligible_surfaces": ["text"], "authority": "Synthetic fixture only",
        "budget": "Equal synthetic local comparison budget", "metric_definitions": {key: "Synthetic fixture per-task outcome or unknown"
            for key in ("source_compliance", "task_success", "corrections", "reminders", "wall_minutes", "review_minutes", "usage")}}
    write(base / "protocol.json", protocol_spec)
    protocol = command("agent-a", "protocol-freeze", "--file", "protocol.json")
    versions = {key: {"id": method["id"], "sha256": method["sha256"]} for key, method in selected["methods"].items()}
    # These independent synthetic records exercise the ordinary-task contract; the old build fixture is never relabeled.
    for i in range(3):
        tid = f"synthetic-baseline-{i}"
        measured = {**task, "id": tid, "constraints": ["Synthetic source-review fixture, no real outcome evidence"],
            "measurement": {"protocol_id": protocol["id"], "protocol_sha256": protocol["sha256"], "purpose": "ordinary-work",
                "work_type": protocol["task_family"], "host": "fixture-host", "surface": "text", "phase": "baseline"}}
        write(base / (tid + ".task.json"), measured)
        command("agent-a", "task-create", "--file", tid + ".task.json")
        command("agent-a", "task-brief", tid)
        command("agent-a", "task-start", tid)
        delivery = command("agent-a", "deliver", "--host", "fixture-host", "--task", tid, "--project", "fixture-project",
                           "--output", "evidence/" + tid + ".delivery.json", program="host.py")
        write(base / (tid + ".result.json"), {"delivery_sha256": delivery["receipt_sha256"], "agent_id": "agent-a", "host": "fixture-host",
            "surface": "text", "task_id": tid, "project": "fixture-project", "observation_id": tid, "phase": "baseline",
            "protocol_id": protocol["id"], "protocol_sha256": protocol["sha256"], "method_versions": versions,
            "source_artifact": "source.md", "source_sha256": hashlib.sha256((base / "source.md").read_bytes()).hexdigest(),
            "source_available": True, "source_before_judgment": "success", "corrections": 0, "reminders": 0,
            "method_step": "Synthetic source-read step", "visible_output": "Synthetic source checked",
            "task_success": True, "experience_disposition": "success", "signals": []})
        command("agent-a", "capture", "--delivery", "evidence/" + tid + ".delivery.json", "--file", tid + ".result.json", program="host.py")
        command("agent-a", "task-complete", tid, "--note", "Synthetic source-review acceptance")
    experience = {"id": "fixture-episode", "outcome": "Verify bounded proposal mechanics", "experience_kind": "success",
                  "observation": "Isolated fixture source is readable", "hypothesis": "One extra fixture step can be compared",
                  "authority": "Fixture demonstration only", "owner": "fixture operator", "budget": protocol["budget"],
                  "stop": "After rollback", "sources": [{"path": "source.md", "anchor": "Fixture evidence:", "purpose": "fixture source"}],
                  "checks": [{"question": "Does the fixture improve?", "evidence_kind": "mechanical", "acceptance": "Synthetic cases only"}],
                  "alternatives": [{"id": "keep-current", "applicability": "Real work", "tradeoff": "No fixture change"}]}
    write(base / "experience.json", experience)
    packet = command("agent-a", "packet", "--file", "experience.json", program="experience.py")
    candidate = copy.deepcopy(selected["methods"]["working"]["body"])
    candidate.update(id="fixture-working-v2", provenance="Synthetic command demonstration; no real adoption authority")
    candidate["steps"].append("Fixture-only additional step; not approved for real use.")
    proposal = {"id": "fixture-proposal", "target": "working", "surface": "workflow", "agenda": "Isolated mechanics",
                "authority": "Fixture demonstration", "rationale": "Exercise controls", "expected_benefit": "Fixture pass",
                "cost": "Unmeasured fixture", "feedback": "Synthetic", "limitation": "No real improvement evidence",
                "proposer": "fixture-proposer", "candidate": candidate, "alternatives": ["Keep original for real work"],
                "lineage": {"protocol_id": protocol["id"], "protocol_sha256": protocol["sha256"], "experience_packet": packet["packet"],
                    "signal_ids": [], "observation_ids": [], "diagnosis": "unknown", "intervention": "investigate",
                    "prediction": {"defect": "synthetic-defect", "metric": "task_success", "direction": "higher", "expected": "case-0 passes", "case_ids": ["case-0"]},
                    "acceptance_checks": ["Synthetic cases only"], "budget": protocol["budget"], "rollback": versions["working"]}}
    write(base / "proposal.json", proposal)
    command("agent-a", "export", "--packet", packet["packet"], "--proposal", "proposal.json", program="experience.py")
    candidate_hash = hashlib.sha256(json.dumps(candidate, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    comparison = {"proposal": "fixture-proposal", "candidate_sha256": candidate_hash, "based_on": selected["accepted"],
                  "protocol_id": protocol["id"], "protocol_sha256": protocol["sha256"], "improver": versions["improvement"],
                  "reviewer": "fixture-reviewer", "hard_blockers": [], "budget_met": True,
                  "cases": [{"id": f"case-{i}", "role": "development" if i < 3 else "held-back",
                             "current": "fail" if i == 0 else "pass", "candidate": "pass", "evidence": "Synthetic fixture judgment"} for i in range(4)]}
    def receipt(path):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    tested = {**versions, "working": {"id": candidate["id"], "sha256": candidate_hash}}
    for case in comparison["cases"]:
        input_path = base / (case["id"] + ".input.json")
        write(input_path, {"synthetic_case": case["id"]})
        case.update(defect="synthetic-defect", input=receipt(input_path), tools=["synthetic-local-reader"], budget=protocol["budget"])
        for side, methods, outcome in (("baseline", versions, case["current"]), ("candidate", tested, case["candidate"])):
            case_output = base / (case["id"] + "." + side + ".output.json")
            write(case_output, {"fixture_only": True, "outcome": outcome})
            artifact = base / (case["id"] + "." + side + ".report.json")
            write(artifact, {"case_id": case["id"], "input_sha256": case["input"]["sha256"], "methods": methods,
                "tools": case["tools"], "budget": case["budget"], "budget_met": True, "outcome": outcome, "hard_failures": [], "output": receipt(case_output)})
            case[side + "_artifact"] = receipt(artifact)
    write(base / "comparison.json", comparison)
    command("agent-a", "proposal-evaluate", "fixture-proposal", "--file", "comparison.json")
    write(base / "approval.txt", f"SYNTHETIC APPROVAL FIXTURE, not a statement by Operator: fixture-proposal {candidate_hash}\n")
    decision = {"authority": "Fixture demonstration only", "actor": "fixture-operator", "scope": "local-procedure",
                "rationale": "Synthetic comparison exercise", "reviewer": "fixture-reviewer", "comparison": "comparison.json",
                "approval": {"by": "Operator", "reference": "SYNTHETIC fixture approval, not real authorization", "path": "approval.txt"}}
    write(base / "decision.json", decision)
    command("agent-a", "freeze", "--authority", "Fixture", "--note", "Verify refusal")
    command("agent-a", "adopt", "fixture-proposal", "--file", "decision.json", succeeds=False)
    command("agent-a", "unfreeze", "--authority", "Fixture", "--note", "Continue fixture")
    command("agent-a", "adopt", "fixture-proposal", "--file", "decision.json")
    command("agent-a", "freeze", "--authority", "Fixture", "--note", "Rollback remains available")
    command("agent-a", "rollback", selected["accepted"]["working"], "--authority", "Fixture", "--note", "Restore starting version")
    command("agent-a", "activation")
    b_unchanged = b_before == bpath.read_bytes()
    if not b_unchanged:
        raise RuntimeError("Agent B state changed")
    report = {"ok": True, "fixture_only": True, "agent_b_unchanged": b_unchanged, "command_count": len(journal),
              "relocated_bundle": str(bundle), "configs": {k: str(v) for k, v in configs.items()}, "commands": journal}
    write(output / "commands.json", report)
    return {k: v for k, v in report.items() if k != "commands"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, help="New directory; refuses existing paths")
    args = parser.parse_args()
    print(json.dumps(demonstrate(args.output), indent=2))
