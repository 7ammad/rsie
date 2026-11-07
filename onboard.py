"""Initialize one independent agent workspace and an explicit manual host contract."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import uuid

import rsie_core


def _write(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf8")


def onboard(root, agent_id, methods, host):
    rsie_core.identifier(agent_id)
    rsie_core.identifier(host)
    # IDs are directory names too; reject Windows device names on every host.
    reserved = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)),
                *(f"lpt{i}" for i in range(1, 10))}
    rsie_core.require(agent_id.split(".")[0].casefold() not in reserved and not agent_id.endswith("."),
                      "Agent ID is not a portable directory name")
    namespace = Path(root).resolve()
    source = Path(methods).resolve(strict=True)
    seed_bytes = source.read_bytes()
    seed = json.loads(seed_bytes.decode("utf-8-sig"))
    rsie_core.initial_state(seed, agent_id)  # Validate before creating any workspace paths.
    rsie_core.require(not namespace.exists() or namespace.is_dir(), "Workspace root is not a directory")
    namespace.mkdir(parents=True, exist_ok=True)
    lock = namespace / ".onboard-lock"
    try:
        lock.mkdir()  # Serialize cooperative namespace writers; never replace a lock.
    except FileExistsError as exc:
        raise rsie_core.WorkflowError("Workspace namespace is locked; no workspace created") from exc
    stage = None
    try:
        destination = namespace / agent_id
        for child in namespace.iterdir():
            rsie_core.require(child.name.casefold() != agent_id.casefold(), "Workspace path/identity collision")
            if child.is_dir() and (child / "config.json").is_file():
                existing = json.loads((child / "config.json").read_text(encoding="utf-8-sig"))
                rsie_core.require(isinstance(existing, dict), "Invalid namespace configuration")
                rsie_core.require(str(existing.get("agent_id", "")).casefold() != agent_id.casefold(),
                                  "Agent identity collision in workspace root")
        if os.name == "nt":
            # Windows private tempfile DACLs survive rename and exclude the
            # project's authorized sandbox identities. Inherit this parent.
            candidate_stage = namespace / (".onboard-" + uuid.uuid4().hex)
            candidate_stage.mkdir()
            stage = candidate_stage  # Cleanup owns it only after exclusive creation succeeds.
        else:
            stage = Path(tempfile.mkdtemp(prefix=".onboard-", dir=namespace))
        (stage / "methods.json").write_bytes(seed_bytes)
        (stage / "evidence").mkdir()
        config = {"agent_id": agent_id, "state_path": "state.json", "evidence_dir": "evidence",
                  "methods_path": "methods.json", "measurement_hosts": [host]}
        _write(stage / "config.json", config)
        rsie_core.run(stage / "config.json", ["init"])
        activation = rsie_core.run(stage / "config.json", ["activation"])
        engine = Path(__file__).resolve().parent
        contract = {
            "schema": "rsie-host-contract-v1", "agent_id": agent_id, "host": host,
            "config": "config.json", "capability": "instruction-followed/manual",
            "automatic_activation_verified": False, "voice_verified": False,
            "native_hooks": "pending T05", "initial_methods": activation["methods"],
            "seed": {"path": "methods.json", "source_path": str(source),
                     "sha256": hashlib.sha256(seed_bytes).hexdigest(), "provenance": seed.get("provenance")},
            "paths": {"state": "state.json", "evidence": "evidence"},
            "delivery": {"schema": "rsie-host-delivery-v1", "entrypoint": str(engine / "host.py"),
                         "arguments": ["--config", "{workspace}/config.json", "deliver", "--host", host,
                                       "--task", "{task_id}", "--project", "{register_ref}",
                                       "--output", "evidence/{new_receipt}.json", "--surface", "text"]},
            "core": {"entrypoint": str(engine / "cli.py"), "config": "{workspace}/config.json"},
            "boundaries": ["Resolve config and storage paths relative to the workspace.",
                           "Create the task in this agent state; project must equal its register_ref.",
                           "Deliver current exact selected methods and task context anew for each task.",
                           "Delivery output must be a new file inside evidence; read source artifacts without rewriting them.",
                           "Export alone does not prove application, host compatibility, native activation or voice use."]}
        _write(stage / "host-contract.json", contract)
        rsie_core.require(not destination.exists(), "Workspace path collision")
        os.rename(stage, destination)
        stage = None
        return {"workspace": str(destination), "config": str(destination / "config.json"),
                "contract": str(destination / "host-contract.json"), "capability": contract["capability"]}
    finally:
        if stage is not None:
            shutil.rmtree(stage)
        lock.rmdir()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "agent-id", "methods", "host"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args(argv)
    try:
        result = onboard(args.root, args.agent_id, args.methods, args.host)
        print(json.dumps({"ok": True, "result": result}, indent=2))
        return 0
    except (rsie_core.WorkflowError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
