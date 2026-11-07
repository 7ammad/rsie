"""Evaluate evidence with a restricted Codex reviewer and verify its execution receipt."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from ledger_intake import atomic_write, writer_lock

LABELS = ["scope_omission", "unsupported_completion", "other_mistake", "working_method", "none", "uncertain"]


def valid_receipt(receipt, fingerprint, model, policy_hash, ids):
    if not isinstance(receipt, dict) or (receipt.get("packet_sha256"), receipt.get("model"),
            receipt.get("policy_sha256")) != (fingerprint, model, policy_hash):
        return False
    try:
        timestamp = datetime.fromisoformat(receipt["at"])
    except (KeyError, ValueError, TypeError):
        return False
    usage = receipt.get("usage")
    if (timestamp.tzinfo is None or not isinstance(usage, dict)
            or not {"input_tokens", "output_tokens"} <= usage.keys()
            or any(type(v) is not int or v < 0 for k, v in usage.items() if k.endswith("_tokens"))):
        return False
    items = receipt.get("candidates")
    if not isinstance(items, list) or len(items) != len(ids):
        return False
    for item in items:
        if (not isinstance(item, dict) or set(item) != {"id", "label", "reason", "action"}
                or not all(isinstance(v, str) for v in item.values()) or item["label"] not in LABELS):
            return False
    return sorted(item["id"] for item in items) == sorted(ids)


def configured_binary(executable):
    path = Path(executable)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise RuntimeError(f"Configured Codex executable is unavailable: {path}")
    return str(path)


def structured_call(binary, model, prompt, schema):
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
        command = [binary, "exec", "--ignore-user-config", "--ephemeral", "--skip-git-repo-check",
                   "-s", "read-only", "--disable", "shell_tool", "--disable", "apps", "--disable", "hooks",
                   "--disable", "multi_agent", "--disable", "plugins", "--disable", "computer_use",
                   "--disable", "browser_use", "--disable", "browser_use_external", "--disable", "image_generation",
                   "--disable", "view_image", "--disable", "unified_exec", "-c", "project_doc_max_bytes=0", "-c", 'web_search="disabled"',
                   "-c", 'model_reasoning_effort="low"', "-m", model, "--json", "--output-schema",
                   str(work / "schema.json"), "-o", str(work / "answer.json"), "-"]
        result = subprocess.run(command, cwd=work, input=prompt, capture_output=True,
                                timeout=180, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RuntimeError(f"Codex reviewer exited {result.returncode}")
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if any(e.get("item", {}).get("type") not in (None, "agent_message", "reasoning") for e in events):
            raise ValueError("review contained tool activity")
        usage = next(e["usage"] for e in events if e["type"] == "turn.completed")
        answer = json.loads((work / "answer.json").read_text(encoding="utf-8"))
    return answer, usage, result.stdout


def review(cases, out, model, policy, *, executable=None):
    binary = configured_binary(executable) if executable is not None else None
    if not isinstance(cases, list) or not 1 <= len(cases) <= 8:
        raise ValueError("supply one to eight cases")
    ids = []
    for case in cases:
        if not isinstance(case, dict) or set(case) != {"id", "request", "response", "evidence"}:
            raise ValueError("each case requires id, request, response and evidence")
        if not all(isinstance(v, str) for v in case.values()) or not case["id"] or not case["request"]:
            raise ValueError("case fields must be text with a nonempty id and request")
        ids.append(case["id"])
    payload = json.dumps(cases, ensure_ascii=False)
    if len(set(ids)) != len(ids) or len(payload.encode()) > 24000:
        raise ValueError("duplicate case IDs or excerpts exceed 24000 bytes")
    instructions = policy.read_text(encoding="utf-8-sig")
    policy_hash = hashlib.sha256(instructions.encode()).hexdigest()
    fingerprint = hashlib.sha256(json.dumps([model, instructions, cases], sort_keys=True).encode()).hexdigest()
    out.mkdir(parents=True, exist_ok=True)
    destination = out / (fingerprint + ".json")
    with writer_lock(out):
        archived = out / ("policy-" + policy_hash + ".txt")
        if not archived.exists():
            atomic_write(archived, instructions.encode())
        if destination.exists():
            try:
                cached = json.loads(destination.read_text(encoding="utf-8"))
                if valid_receipt(cached, fingerprint, model, policy_hash, ids):
                    return destination
            except ValueError:
                pass
        fields = {"id": {"type": "string"}, "label": {"type": "string", "enum": LABELS},
                  "reason": {"type": "string"}, "action": {"type": "string"}}
        item = {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}
        schema = {"type": "object", "required": ["cases"], "additionalProperties": False,
                  "properties": {"cases": {"type": "array", "items": item}}}
        if binary is None:
            binary = shutil.which("codex")
        if not binary:
            raise RuntimeError("Codex CLI missing")
        answer, usage, _ = structured_call(binary, model, instructions+"\n\n"+payload, schema)
        findings = answer["cases"]
        receipt = dict(model=model, policy_sha256=policy_hash, at=datetime.now(timezone.utc).isoformat(),
                       usage=usage, candidates=findings, packet_sha256=fingerprint)
        if not valid_receipt(receipt, fingerprint, model, policy_hash, ids):
            raise ValueError("reviewer returned an invalid receipt")
        atomic_write(destination, json.dumps(receipt, indent=2).encode())
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("packet", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default="gpt-6.1-sol")
    args = parser.parse_args()
    print(review(json.loads(args.packet.read_text(encoding="utf-8-sig")), args.out, args.model,
                 Path(__file__).with_name("behavior_reviewer.md")))
