"""Manual host delivery and evidence capture around the shared RSIE core."""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import rsie_core

def _require(condition, message):
    if not condition:
        raise rsie_core.WorkflowError(message)


def _path(config, value):
    p = Path(value)
    return (p if p.is_absolute() else Path(config["base_dir"]) / p).resolve()


def _read(path):
    value = json.loads(rsie_core.filesystem_path(path).read_text(encoding="utf-8-sig"))
    _require(isinstance(value, dict), f"Expected JSON object: {path}")
    return value


def _hash(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    return hashlib.sha256(data).hexdigest()


def _identifier(value, label):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value), f"Invalid {label}")
    return value


def _write_new(path, value):
    rsie_core.filesystem_path(path.parent).mkdir(parents=True, exist_ok=True)
    with rsie_core.filesystem_path(path).open("x", encoding="utf8") as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False)
        stream.write("\n")


def _snapshot(config_path, task_id):
    task = rsie_core.run(config_path, ["task-show", task_id])
    activation = rsie_core.run(config_path, ["activation"])
    return task, activation


def deliver(config_path, host, task_id, project, output, surface="text"):
    """Export exact selected methods and current task context; never invoke a host."""
    config = rsie_core.read_config(config_path)
    _identifier(host, "host")
    _require(surface in ("text", "voice", "unknown"), "Unsupported surface")
    _require(isinstance(project, str) and project.strip(), "Project is required")
    destination = _path(config, output)
    evidence_dir = Path(config["evidence_dir"])
    _require(destination.is_relative_to(evidence_dir), "Delivery output must be inside the configured evidence directory")
    task, activation = _snapshot(config_path, task_id)
    _require(task["task"]["register_ref"] == project, "Task project reference mismatch")
    _require(task["task"]["status"] in ("ready", "running"), "Task is not ready or running")
    receipt = {
        "schema": "rsie-host-delivery-v1", "agent_id": config["agent_id"], "host": host,
        "surface": surface, "task_id": task_id, "project": project,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "capability": "instruction-followed/manual", "automatic_activation_verified": False,
        "voice_verified": False, "marker": activation["marker"],
        "accepted": activation["accepted"], "methods": activation["methods"],
        "task": task["task"], "current_context": task["effective_context"],
    }
    if activation.get("artifacts"):
        receipt["artifacts"] = activation["artifacts"]
    binding = task["task"].get("measurement")
    if binding:
        _require(binding["host"] == host and binding["surface"] == surface, "Delivery host/surface differs from task registration")
        protocol = rsie_core.run(config_path, ["protocol-read", binding["protocol_id"]])
        _require(protocol["sha256"] == binding["protocol_sha256"], "Delivery protocol changed")
        _require({k: {"id": v["id"], "sha256": v["sha256"]} for k, v in activation["methods"].items()} == binding["methods"], "Delivery methods differ from registered phase")
        _require(activation.get("artifacts", {}) == binding.get("artifacts", {}), "Delivery artifacts differ from registered phase")
        receipt.update(protocol=protocol, measurement=binding)
    receipt["receipt_sha256"] = _hash(receipt)
    _write_new(destination, receipt)
    return receipt


def capture(config_path, delivery, result_file):
    """Validate delivery freshness and atomically capture result plus linked experience."""
    config = rsie_core.read_config(config_path)
    delivery_path = _path(config, delivery)
    source_path = _path(config, result_file)
    _require(delivery_path.is_relative_to(Path(config["evidence_dir"])), "Delivery must be inside the configured evidence directory")
    receipt = _read(delivery_path)
    result = _read(source_path)
    _require(receipt.get("schema") == "rsie-host-delivery-v1", "Unsupported delivery schema")
    checksum = receipt.get("receipt_sha256")
    _require(checksum == _hash({k: v for k, v in receipt.items() if k != "receipt_sha256"}), "Delivery receipt integrity failure")
    _require(receipt.get("agent_id") == config["agent_id"], "Delivery agent mismatch")
    _identifier(receipt.get("host"), "delivery host")
    for field in ("agent_id", "host", "surface", "task_id", "project"):
        _require(result.get(field) == receipt.get(field), f"Capture {field} mismatch")
    _require(result.get("delivery_sha256") == checksum, "Capture delivery hash mismatch")
    _require(("source_artifact" in result) == ("source_sha256" in result), "Source artifact and hash must be supplied together")
    if "source_artifact" in result:
        artifact = _path(config, result["source_artifact"])
        _require(rsie_core.filesystem_path(artifact).is_file(), "Source artifact does not exist")
        _require(result.get("source_sha256") == hashlib.sha256(rsie_core.filesystem_path(artifact).read_bytes()).hexdigest(), "Source artifact hash mismatch")
    _require(isinstance(result.get("method_step"), str) and result["method_step"].strip(), "Actual method step is required")
    _require(isinstance(result.get("visible_output"), str) and result["visible_output"].strip(), "Visible host output is required")
    _require(rsie_core.filesystem_path(source_path).stat().st_mtime_ns >= rsie_core.filesystem_path(delivery_path).stat().st_mtime_ns, "Result predates delivery")
    _require(result.get("source_before_judgment") in ("success", "failure", "unknown"), "Invalid source outcome")
    _require(type(result.get("source_available")) is bool, "source_available must be boolean")
    for field in ("corrections", "reminders"):
        _require(type(result.get(field)) is int and result[field] >= 0,
                 f"{field} must be an observed whole number >= 0; missing or unknown counts cannot imply zero")
    task, activation = _snapshot(config_path, receipt["task_id"])
    _require(task["task"]["register_ref"] == receipt["project"], "Task project changed")
    _require(task["task"]["status"] in ("ready", "running"), "Task is no longer active")
    _require(task["task"] == receipt["task"] and task["effective_context"] == receipt["current_context"], "Task context changed; deliver again")
    for field in ("marker", "accepted", "methods"):
        _require(activation[field] == receipt[field], "Selected method version changed; deliver again")
    _require(result.get("method_versions") == {k: {"id": v["id"], "sha256": v["sha256"]} for k, v in receipt["methods"].items()}, "Capture method versions mismatch")
    phase = result.get("phase", "activation-check")
    binding = receipt.get("measurement")
    if binding:
        for key in ("phase", "protocol_id", "protocol_sha256"):
            _require(result.get(key) == binding[key], f"Capture {key} mismatch")
        _require("source_artifact" in result, "Ordinary result requires source artifact/hash")
    else:
        _require(phase == "activation-check", "Unregistered host tasks support activation-check only")
    spec = {"id": result.get("observation_id"), "agent_id": config["agent_id"], "task": receipt["task_id"],
            "host": receipt["host"], "project": receipt["project"], "surface": receipt["surface"],
            "phase": phase, "marker": receipt["marker"], "methods": result["method_versions"],
            "evidence": str(source_path), "source_before_judgment": result["source_before_judgment"],
            "source_available": result["source_available"], "corrections": result["corrections"],
            "reminders": result["reminders"], "method_step": result["method_step"],
            "review_minutes": result.get("review_minutes"), "wall_minutes": result.get("wall_minutes", "unknown"),
            "usage": result.get("usage", "unknown"), "visible_output": result["visible_output"]}
    if receipt.get("artifacts"):
        spec.update(artifact_versions=result.get("artifact_versions"), artifact_use=result.get("artifact_use"))
    _identifier(spec["id"], "observation_id")
    if binding:
        spec.update(protocol_id=result["protocol_id"], protocol_sha256=result["protocol_sha256"],
                    proposal=result.get("proposal"), experience_disposition=result.get("experience_disposition"),
                    task_success=result.get("task_success", "unknown"),
                    source_artifact=str(_path(config, result["source_artifact"])), source_sha256=result["source_sha256"])
        if "supersedes" in result:
            _identifier(result["supersedes"], "supersedes observation ID")
            spec["supersedes"] = result["supersedes"]
    payload = {"observation": spec, "delivery": receipt}
    _require(not ("signals" in result and "signal" in result), "Use signals list or legacy signal, not both")
    signals = result.get("signals", [result["signal"]] if "signal" in result else [])
    _require(isinstance(signals, list), "signals must be a list")
    payload["signals"] = []
    for signal in signals:
        _require(isinstance(signal, dict), "signal must be an object")
        signal_spec = {"id": signal.get("id"), "agent_id": config["agent_id"], "task": receipt["task_id"],
                       "host": receipt["host"], "project": receipt["project"], "surface": receipt["surface"],
                       "kind": signal.get("kind"), "diagnosis": signal.get("diagnosis"),
                       "observation": signal.get("observation"), "attribution": signal.get("attribution"),
                       "marker": receipt["marker"], "methods": result["method_versions"], "source": str(source_path)}
        _identifier(signal_spec["id"], "signal id")
        if binding:
            _require(isinstance(signal.get("source"), str) and signal["source"].strip(), "Ordinary signal requires linked source")
            signal_spec.update(observation_id=signal.get("observation_id"),
                               source=str(_path(config, signal["source"])), source_sha256=signal.get("source_sha256"))
        for key in ("prior_action", "prior_proposal"):
            if key in signal:
                signal_spec[key] = signal[key]
        payload["signals"].append(signal_spec)
    spec_path = Path(config["evidence_dir"]) / f"{spec['id']}.capture.json"
    _require(not rsie_core.filesystem_path(spec_path).exists(), "Capture observation ID already has evidence; replacement needs a new ID")
    _write_new(spec_path, payload)
    try:
        recorded = rsie_core.run(config_path, ["host-capture", "--file", str(spec_path)])
    except Exception:
        rsie_core.filesystem_path(spec_path).unlink()
        raise
    return {"delivery_sha256": checksum, "observation": recorded["observation"], "signal": recorded["signal"], "signals": recorded["signals"], "evidence": str(source_path), "capability": "instruction-followed/manual", "measurement_eligible": recorded["observation"]["measurement_eligible"]}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", required=True)
    sub = p.add_subparsers(dest="command", required=True)
    d = sub.add_parser("deliver")
    d.add_argument("--host", required=True, help="Explicit safe host ID; manual delivery only")
    d.add_argument("--task", required=True)
    d.add_argument("--project", required=True)
    d.add_argument("--output", required=True)
    d.add_argument("--surface", choices=("text", "voice"), default="text")
    c = sub.add_parser("capture")
    c.add_argument("--delivery", required=True)
    c.add_argument("--file", required=True)
    args = p.parse_args(argv)
    try:
        value = deliver(args.config, args.host, args.task, args.project, args.output, args.surface) if args.command == "deliver" else capture(args.config, args.delivery, args.file)
        print(json.dumps({"ok": True, "result": value}, indent=2, ensure_ascii=True))
        return 0
    except (rsie_core.WorkflowError, OSError, ValueError, KeyError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        return 1


if __name__ == "__main__":
    sys.exit(main())
