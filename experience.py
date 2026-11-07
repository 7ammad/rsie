"""Portable source-evidence packets and proposal export through the shared RSIE core."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

import rsie_core


KINDS = ("success", "friction", "capability")
EVIDENCE_KINDS = ("mechanical", "artifact-review", "observed-execution", "owner-judgment")
SURFACES = ("skill", "tool", "workflow", "improvement-method")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def required(obj, names):
    require(isinstance(obj, dict), "Expected a JSON object")
    for name in names.split():
        require(isinstance(obj.get(name), str) and obj[name].strip(), "Required text: " + name)


def identifier(value, label):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}", value), "Invalid " + label + " ID")
    return value


def resolve_input(config, path):
    p = Path(path)
    return (Path(config["base_dir"]) / p).resolve(strict=True) if not p.is_absolute() else p.resolve(strict=True)


def read_json(path):
    value = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    require(isinstance(value, dict), "Expected a JSON object")
    return value


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def selected(loaded):
    require(isinstance(loaded, dict) and set(loaded) == {"working", "improvement"}, "Missing selected methods")
    methods = {}
    for kind, method in loaded.items():
        required(method, "id sha256")
        methods[kind] = {"id": method["id"], "sha256": method["sha256"]}
    return methods


def _exclusive(path, value):
    with path.open("x", encoding="utf-8") as stream:
        stream.write(value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False))


def packet(config_path, file):
    config = rsie_core.read_config(config_path)
    spec = read_json(resolve_input(config, file))
    required(spec, "id outcome experience_kind observation hypothesis authority owner budget stop")
    identifier(spec["id"], "episode")
    require(spec["experience_kind"] in KINDS, "experience_kind: success, friction or capability")
    for field in ("sources", "checks", "alternatives"):
        require(isinstance(spec.get(field), list) and spec[field], "Sources, checks and complementary alternatives are required")
    receipts, excerpts = [], []
    for item in spec["sources"]:
        required(item, "path anchor purpose")
        source = resolve_input(config, item["path"])
        source_bytes = source.read_bytes()
        lines = source_bytes.decode("utf-8-sig").splitlines()
        matches = [n for n, line in enumerate(lines) if item["anchor"] in line]
        require(len(matches) == 1, "Anchor must match exactly one line: " + item["anchor"])
        n = matches[0]
        count = item.get("lines", 4)
        require(type(count) is int, "Source lines must be an integer")
        end = min(len(lines), n + min(max(count, 1), 20))
        receipts.append({"path": str(source), "sha256": hashlib.sha256(source_bytes).hexdigest(), "start": n + 1, "end": end, "purpose": item["purpose"]})
        excerpts.append("\n".join(f"{j + 1}: {lines[j]}" for j in range(n, end)))
    for check in spec["checks"]:
        required(check, "question evidence_kind acceptance")
        require(check["evidence_kind"] in EVIDENCE_KINDS, "Unknown evidence kind")
    for alternative in spec["alternatives"]:
        required(alternative, "id applicability tradeoff")
    loaded = rsie_core.run(config_path, ["load"])
    methods = selected(loaded)
    # Keep the consumed bodies as imported, including each method's provenance.
    record = {"agent_id": config["agent_id"], "experience": spec, "loaded": loaded, "receipts": receipts}
    directory = Path(config["evidence_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (spec["id"] + ".packet.json")
    summary = directory / (spec["id"] + ".packet.md")
    require(not path.exists() and not summary.exists(), "Packet already exists")
    body = "# Decision packet: " + spec["outcome"] + "\n\n"
    body += "Agent: " + config["agent_id"] + "\n\nObservation: " + spec["observation"] + "\n\nHypothesis: " + spec["hypothesis"] + "\n\n"
    body += "Budget: " + spec["budget"] + "\nStop: " + spec["stop"] + "\n\n"
    body += "Consumed methods: " + json.dumps(methods, ensure_ascii=False) + "\n\n"
    for receipt, excerpt in zip(receipts, excerpts):
        body += f"Source: {receipt['path']} (lines {receipt['start']}-{receipt['end']}; SHA256 {receipt['sha256']})\nPurpose: {receipt['purpose']}\n\n{excerpt}\n\n"
    body += "Checks and retained alternatives\n\n" + json.dumps({"checks": spec["checks"], "alternatives": spec["alternatives"]}, indent=2, ensure_ascii=False)
    created = []
    try:
        _exclusive(path, record)
        created.append(path)
        _exclusive(summary, body)
        created.append(summary)
    except OSError:
        for item in created:
            item.unlink()
        raise
    return {"packet": str(path), "summary": str(summary), "sources": len(receipts), "loaded": methods, "agent_id": config["agent_id"]}


def verify(config_path, packet_path):
    config = rsie_core.read_config(config_path)
    path = resolve_input(config, packet_path)
    record = read_json(path)
    require(record.get("agent_id") == config["agent_id"], "Packet agent identity mismatch")
    receipts = record.get("receipts")
    require(isinstance(receipts, list) and receipts, "Missing source receipts")
    for receipt in receipts:
        required(receipt, "path sha256 purpose")
        require(sha(receipt["path"]) == receipt["sha256"], "Source changed; prepare a fresh packet: " + receipt["path"])
    current = selected(rsie_core.run(config_path, ["activation"])["methods"])
    require(selected(record.get("loaded")) == current, "Methods changed; prepare a fresh packet")
    for method in record["loaded"].values():
        require(isinstance(method.get("procedure"), dict) and rsie_core.digest(method["procedure"]) == method["sha256"],
                "Consumed method body does not match its hash; prepare a fresh packet")
    return {"agent_id": config["agent_id"], "sources_unchanged": True, "methods_unchanged": True, "packet": str(path)}


def export(config_path, packet_path, proposal_path):
    config = rsie_core.read_config(config_path)
    packet_file = resolve_input(config, packet_path)
    verification = verify(config_path, packet_file)
    record = read_json(packet_file)
    proposal = read_json(resolve_input(config, proposal_path))
    required(proposal, "id target surface proposer")
    identifier(proposal["id"], "proposal")
    require(proposal["surface"] in SURFACES, "Unsupported implementation surface; curriculum remains optional")
    require(proposal["target"] in ("working", "improvement"), "Unsupported target")
    require((proposal["surface"] == "improvement-method") == (proposal["target"] == "improvement"), "Improver changes must target improvement")
    require("rsie" not in proposal, "Proposal already has RSIE provenance")
    if "lineage" in proposal:
        require(isinstance(proposal["lineage"], dict), "Proposal lineage must be an object")
        named_packet = proposal["lineage"].get("experience_packet")
        require(named_packet is None or resolve_input(config, named_packet) == packet_file, "Proposal lineage must consume the exported experience packet")
        proposal["lineage"]["experience_packet"] = str(packet_file)
    proposal["rsie"] = {"agent_id": config["agent_id"], "packet": str(packet_file), "source_receipts": record["receipts"],
                        "experience": record["experience"], "loaded": record["loaded"]}
    directory = Path(config["evidence_dir"])
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (proposal["id"] + ".export.json")
    require(not path.exists(), "Export already exists")
    _exclusive(path, proposal)
    try:
        result = rsie_core.run(config_path, ["propose", "--file", str(path)])
    except Exception:
        path.unlink()
        raise
    rsie_core.run(config_path, ["proposal-read", proposal["id"], "--path", str(packet_file), "--note",
                                "Source-backed experience packet; semantic assessment supplied separately"])
    return {"export": str(path), "proposal": result["id"], "used_improvement": result["used_improvement"]["id"],
            "agent_id": verification["agent_id"], "qualification": result["qualification"],
            "next": "Evaluate the exact traced candidate; then record separate approval and adoption. Legacy unqualified exports cannot be adopted."}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("packet")
    p.add_argument("--file", required=True)
    p = commands.add_parser("verify")
    p.add_argument("--packet", required=True)
    p = commands.add_parser("export")
    p.add_argument("--packet", required=True)
    p.add_argument("--proposal", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "packet":
            result = packet(args.config, args.file)
        elif args.command == "verify":
            result = verify(args.config, args.packet)
        else:
            result = export(args.config, args.packet, args.proposal)
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False, indent=2))
        return 0
    except (rsie_core.WorkflowError, ValueError, OSError, KeyError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
