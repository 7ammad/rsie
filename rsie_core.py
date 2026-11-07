"""Portable RSIE workflow. Explicit configuration; no external dispatch."""
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import uuid
from contextvars import ContextVar
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

_CONFIG = ContextVar("rsie_config")
KINDS = ("working", "improvement")
TERMINAL = ("completed", "canceled")
SURFACES = ("text", "voice")
OUTCOMES = ("pass", "fail")
APPROVER = "Operator"
WINDOW_DAYS = 14
METRIC_DIRECTIONS = {"task_success": "higher", "source_compliance": "higher", "corrections": "lower", "reminders": "lower", "wall_minutes": "lower", "review_minutes": "lower"}


class WorkflowError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise WorkflowError(message)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def stamp():
    return datetime.now(timezone.utc).isoformat()


def fields(obj, names):
    for name in names.split():
        require(isinstance(obj.get(name), str) and obj[name].strip(), f"Missing nonempty field: {name}")


def strings(value, name):
    require(isinstance(value, list) and value and all(isinstance(x, str) and x.strip() for x in value),
            f"{name} must be a nonempty list of strings")


def choice(obj, name, allowed):
    require(isinstance(obj.get(name), str) and obj[name] in allowed, f"{name} must be one of: {', '.join(allowed)}")


def count(obj, name):
    require(type(obj.get(name)) is int and obj[name] >= 0, f"{name} must be a whole number >= 0")


def same(a, b):
    return a.strip().casefold() == b.strip().casefold()


def names(text, pid):
    """Whole-token match: an approval naming p10 does not name p1."""
    return re.search(r"(?<![A-Za-z0-9._-])" + re.escape(pid) + r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])", text) is not None


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", value), "Invalid ID")
    return value


def filesystem_path(value):
    """Extended Windows syntax for local IO only; stored identities stay normal."""
    name = os.path.abspath(os.fspath(value))
    if os.name == "nt" and not name.startswith("\\\\?\\"):
        name = "\\\\?\\UNC\\" + name[2:] if name.startswith("\\\\") else "\\\\?\\" + name
    return Path(name)


def read_json(path):
    p = Path(path)
    if not p.is_absolute():
        p = Path(_CONFIG.get()["base_dir"]) / p
    return json.loads(filesystem_path(p).read_text(encoding="utf-8-sig"))


def read_config(path):
    """Resolve all storage paths against the config, independent of cwd."""
    source = Path(path).resolve(strict=True)
    raw = json.loads(filesystem_path(source).read_text(encoding="utf-8-sig"))
    require(isinstance(raw, dict), "Configuration must be an object")
    fields(raw, "agent_id state_path evidence_dir methods_path")
    identifier(raw["agent_id"])
    base = source.parent
    result = {"agent_id": raw["agent_id"], "base_dir": str(base)}
    for key in ("state_path", "evidence_dir", "methods_path"):
        result[key] = str((base / raw[key]).resolve())
    hosts = raw.get("measurement_hosts", [])
    require(isinstance(hosts, list) and all(isinstance(x, str) and x.strip() for x in hosts), "measurement_hosts must be a list of host IDs")
    result["measurement_hosts"] = hosts
    locations = raw.get("artifact_locations", {})
    require(isinstance(locations, dict), "artifact_locations must be an object")
    result["artifact_locations"] = {}
    for name, location in locations.items():
        identifier(name)
        fields({"location": location}, "location")
        result["artifact_locations"][name] = str((base / location).resolve())
    return result


def file_receipt(path, note):
    fields({"note": note}, "note")
    p = Path(path)
    if not p.is_absolute():
        p = Path(_CONFIG.get()["base_dir"]) / p
    resolved = str(filesystem_path(p).resolve(strict=True))
    if os.name == "nt" and resolved.startswith("\\\\?\\"):
        resolved = "\\\\" + resolved[8:] if resolved.startswith("\\\\?\\UNC\\") else resolved[4:]
    p = Path(resolved)
    require(filesystem_path(p).is_file(), "Evidence must be a file")
    body = filesystem_path(p).read_bytes()  # Actual read, not a claim based on the pathname.
    return {"path": str(p), "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body),
            "read_at": stamp(), "assessment": note, "agent_id": _CONFIG.get()["agent_id"]}


def verify_receipts(receipts):
    require(receipts, "Read evidence before claiming completion or adopting a method")
    for r in receipts:
        require(file_receipt(r["path"], r["assessment"])["sha256"] == r["sha256"],
                f"Evidence changed since read: {r['path']}; read it again")


def verify_experience_sources(rsie, agent_id):
    if rsie is None:
        return
    require(isinstance(rsie, dict), "RSIE provenance must be an object")
    require(rsie.get("agent_id", agent_id) == agent_id, "Experience agent identity mismatch")
    if "source_receipts" in rsie:
        receipts = rsie["source_receipts"]
        require(isinstance(receipts, list) and receipts, "Missing experience source receipts")
        for receipt in receipts:
            fields(receipt, "path sha256 purpose")
            require(file_receipt(receipt["path"], receipt["purpose"])["sha256"] == receipt["sha256"],
                    "Experience source changed; prepare a fresh proposal: " + receipt["path"])


def method_check(m):
    fields(m, "id kind owner applicability retention_reason provenance")
    identifier(m["id"])
    require(m["kind"] in KINDS, "Method kind must be working or improvement")
    strings(m.get("steps"), "steps")
    strings(m.get("boundaries"), "boundaries")


def initial_state(seed, agent_id):
    require(isinstance(seed, dict) and isinstance(seed.get("methods"), list), "Invalid method seed")
    require(isinstance(seed.get("accepted"), dict) and set(seed["accepted"]) == set(KINDS), "Seed needs accepted working and improvement methods")
    fields(seed, "authority")
    state = {"schema": 2, "agent_id": agent_id, "revision": 0, "accepted": copy.deepcopy(seed["accepted"]), "methods": {},
             "proposals": {}, "tasks": {}, "events": []}
    state["seed_provenance"] = copy.deepcopy(seed.get("provenance"))
    for entry in seed["methods"]:
        m = entry.get("body") if "body" in entry else entry
        method_check(m)
        require(m["id"] not in state["methods"], "Duplicate method ID")
        expected = entry.get("sha256")
        body = copy.deepcopy(m)
        actual = digest(body)
        require(expected is None or expected == actual, f"Method seed hash mismatch: {m['id']}")
        accepted_before = entry.get("accepted_before", m["id"] in seed["accepted"].values())
        require(type(accepted_before) is bool, "accepted_before must be boolean")
        state["methods"][m["id"]] = {"body": body, "sha256": actual, "accepted_before": accepted_before}
    for kind, mid in state["accepted"].items():
        require(mid in state["methods"] and state["methods"][mid]["body"]["kind"] == kind, "Seed accepted method mismatch")
    event(state, "bootstrap", {"authority": seed["authority"], "accepted": seed["accepted"]})
    return state


def event(state, action, data):
    state["events"].append({"sequence": len(state["events"]) + 1, "agent_id": state["agent_id"], "time": stamp(), "action": action, "data": copy.deepcopy(data)})


def qualify_history(state):
    """Preserve historical records while refusing retroactive qualification."""
    for o in state.get("observations", {}).values():
        if o.get("qualification") not in ("integrated-protocol-v1", "superseded-integrated-protocol-v1", "canceled-integrated-protocol-v1"):
            o["qualification"] = "legacy-unqualified"
            o["measurement_eligible"] = False


@contextmanager
def transaction(path, agent_id, initial=None):
    """One writer, atomic replacement. Never remove someone else's lock."""
    path = Path(path).resolve()
    filesystem_path(path.parent).mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + ".lock")
    try:
        fd = os.open(filesystem_path(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise WorkflowError(f"State is busy: {lock}. Do not force a live writer's lock.")
    os.close(fd)
    tmp = None
    try:
        require(initial is None or not filesystem_path(path).exists(), "State already initialized")
        require(initial is not None or filesystem_path(path).exists(), "State is not initialized; run init explicitly")
        state = initial if initial is not None else read_json(path)
        require(state.get("schema") == 2, "Unsupported state schema")
        require(state.get("agent_id") == agent_id, "State agent identity mismatch")
        qualify_history(state)
        yield state
        state["revision"] += 1
        temporary = (filesystem_path(path.parent / (".state-" + uuid.uuid4().hex)).open("x", encoding="utf8")
                     if os.name == "nt" else tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=path.parent, delete=False))
        with temporary as f:
            tmp = Path(f.name)
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(filesystem_path(tmp), filesystem_path(path))
    finally:
        if tmp and filesystem_path(tmp).exists():
            filesystem_path(tmp).unlink()
        filesystem_path(lock).unlink()


def load_methods(state):
    out = {}
    for kind in KINDS:
        mid = state["accepted"][kind]
        m = state["methods"][mid]
        require(digest(m["body"]) == m["sha256"], f"Method integrity failure: {mid}")
        require(m["body"]["kind"] == kind, "Method kind mismatch")
        out[kind] = {"id": mid, "sha256": m["sha256"], "procedure": m["body"]}
    return out


def artifact_manifest(spec):
    """Pin tested snapshots separately from the configured external application tree."""
    require(isinstance(spec, dict), "Artifact manifest must be an object")
    fields(spec, "id name kind")
    identifier(spec["id"])
    identifier(spec["name"])
    choice(spec, "kind", ("tool", "harness"))
    location = _CONFIG.get()["artifact_locations"].get(spec["name"])
    require(location, "Artifact needs a configured intended location")
    require(spec.get("location", location) == location, "Artifact configured location changed")
    root = Path(location)
    files = spec.get("files")
    require(isinstance(files, list) and files, "Artifact needs a nonempty complete file manifest")
    entries, names_seen = [], set()
    for entry in files:
        require(isinstance(entry, dict), "Artifact file entry must be an object")
        fields(entry, "relative_path snapshot_path sha256")
        relative = Path(entry["relative_path"])
        require(not relative.is_absolute() and not relative.drive and ".." not in relative.parts,
                "Artifact relative path escapes intended location")
        name = relative.as_posix()
        require(name not in ("", ".") and name.casefold() not in names_seen, "Duplicate artifact relative path")
        names_seen.add(name.casefold())
        applied = (root / relative).resolve()
        require(applied.is_relative_to(root), "Artifact path escapes intended location")
        receipt = file_receipt(entry["snapshot_path"], "Immutable tested artifact snapshot")
        snapshot = Path(receipt["path"])
        require(not snapshot.is_relative_to(root) and (not applied.exists() or not snapshot.samefile(applied)),
                "Artifact snapshot must be separate from applied location")
        require(receipt["sha256"] == entry["sha256"], "Artifact snapshot changed")
        entries.append({"relative_path": name, "snapshot_path": receipt["path"], "sha256": receipt["sha256"]})
    return {"id": spec["id"], "name": spec["name"], "kind": spec["kind"], "location": location,
            "files": sorted(entries, key=lambda entry: entry["relative_path"])}


def artifact_record(spec):
    manifest = artifact_manifest(spec)
    return {"id": manifest["id"], "sha256": digest(manifest), "manifest": manifest}


def verify_artifact(record, applied=False):
    require(artifact_record(record["manifest"]) == record, "Artifact manifest identity changed")
    if applied:
        manifest = record["manifest"]
        root = Path(manifest["location"])
        for entry in manifest["files"]:
            receipt = file_receipt(root / entry["relative_path"], "Verified externally applied artifact")
            require(receipt["sha256"] == entry["sha256"], "Applied artifact bytes differ from approved version")
    return record


def load_artifact(state, identity, applied=True):
    record = verify_artifact(state["artifact_versions"][identity], applied)
    authorization = state.get("artifact_authorizations", {}).get(identity)
    if authorization:
        verify_receipts(authorization["evidence"])
    return record


def load_artifacts(state, applied=True):
    return {name: load_artifact(state, identity, applied)
            for name, identity in state.get("accepted_artifacts", {}).items()}


def artifact_use(state, t, spec, native_adapter=None):
    require(t["status"] == "running", "Start task before recording artifact use")
    runnable(state, t)
    fields(spec, "name id sha256 evidence use_step")
    active = load_artifacts(state)
    record = active.get(spec["name"])
    require(record and {key: spec[key] for key in ("id", "sha256")} ==
            {key: record[key] for key in ("id", "sha256")}, "Artifact use version mismatch")
    evidence = file_receipt(spec["evidence"], "Task-specific artifact consumption evidence")
    require(not Path(evidence["path"]).is_relative_to(Path(record["manifest"]["location"])),
            "Use evidence must be retained separately from mutable applied artifact")
    result = {"name": spec["name"], "id": spec["id"], "sha256": spec["sha256"],
              "task_id": t["id"], "use_step": spec["use_step"], "origin": "operator-reported", "evidence": evidence}
    # Only an explicit in-process adapter call may identify native consumption.
    # Public JSON fields cannot promote trusted-operator evidence to that origin.
    if native_adapter is not None:
        native = read_json(evidence["path"])
        modules = {str((Path(record["manifest"]["location"]) / f["relative_path"]).resolve()): f["sha256"]
                   for f in record["manifest"]["files"]}
        require(native_adapter.get("task_id") == t["id"] and native_adapter.get("session_id") and
                native.get("task_id") == t["id"] and native.get("session_id") == native_adapter["session_id"] and
                native.get("name") == record["manifest"]["name"] and native.get("id") == record["id"] and
                native.get("sha256") == record["sha256"] and native.get("modules") == modules and
                all(native_adapter.get("loaded_modules", {}).get(path) == sha for path, sha in modules.items()),
                "Native artifact consumption evidence mismatch")
        result.update(origin="native-loaded-modules", modules=modules, session_id=native_adapter["session_id"])
    previous = t.get("artifact_use", {}).get(spec["name"])
    if previous:
        # Re-reading identical evidence should preserve its original capture receipt.
        if {k: v for k, v in previous["evidence"].items() if k != "read_at"} == \
                {k: v for k, v in result["evidence"].items() if k != "read_at"}:
            result["evidence"] = previous["evidence"]
        if previous == result:
            return previous
    require(not any(same(o["task"], t["id"]) for o in state.get("observations", {}).values()),
            "Cannot replace captured artifact use; create a new task for different consumption")
    t.setdefault("artifact_use", {})[spec["name"]] = result
    event(state, "task_artifact_use", {"task": t["id"], **result})
    return result


def verify_task_artifacts(state, t):
    active = load_artifacts(state)
    if active:
        use = t.get("artifact_use", {})
        require(set(use) == set(active), "Missing task-specific artifact use")
        for name, record in active.items():
            require(use[name].get("task_id") == t["id"], "Artifact use belongs to another task")
            require(all(use[name].get(key) == record[key] for key in ("id", "sha256")), "Stale task artifact use")
            verify_receipts([use[name]["evidence"]])
    return active


def marker(state, accepted=None):
    m = load_methods(state if accepted is None else {**state, "accepted": accepted})
    return "RSIE[{};W={}@{};I={}@{}]".format(state["agent_id"], m["working"]["id"], m["working"]["sha256"][:8],
                                        m["improvement"]["id"], m["improvement"]["sha256"][:8])


def task(state, tid):
    require(tid in state["tasks"], f"Unknown task: {tid}")
    return state["tasks"][tid]


def lineage(state, t):
    chain, seen = [], set()
    while t:
        require(t["id"] not in seen, "Cycle in task ancestry")
        seen.add(t["id"])
        chain.append(t)
        t = task(state, t["parent"]) if t["parent"] else None
    return list(reversed(chain))


def effective(state, t):
    chain = lineage(state, t)
    return {"constraints": [{"task": x["id"], "revision": x["revision"], "rules": x["constraints"]} for x in chain],
            "routes": [{"task": x["id"], "environment": x["environment"], "route": x["route"]} for x in chain],
            "authorization": [{"task": x["id"], "authority": x["authority"], "status": x["status"] if x["status"] in ("canceled", "blocked") else "authorized"} for x in chain]}


def runnable(state, t):
    require(t["status"] not in TERMINAL, "Task is closed")
    require(not any(x["status"] in ("canceled", "blocked") for x in lineage(state, t)), "Task or ancestor blocked/canceled")
    require(not any(task(state, c)["status"] not in TERMINAL for c in t["children"]), "Open child must return before parent resumes")


def current_signature(state, t):
    data = {"context": effective(state, t), "methods": state["accepted"], "revision": t["revision"]}
    if state.get("accepted_artifacts"):
        data["artifacts"] = load_artifacts(state)
    return digest(data)


def brief(state, t):
    runnable(state, t)
    methods = load_methods(state)
    packet = {k: copy.deepcopy(t[k]) for k in ("id", "parent", "root", "owner", "outcome", "acceptance", "remaining", "resume_action", "next_action", "authority", "register_ref")}
    packet.update({"current_context": effective(state, t), "methods": methods, "evidence": t["evidence"], "child_returns": t["returns"],
                   "return_to": t["parent"] or "local root delivery; external owner still integrates"})
    if state.get("accepted_artifacts"):
        packet["artifacts"] = load_artifacts(state)
    t["loaded"] = {"signature": current_signature(state, t), "time": stamp(),
                   "methods": {k: {"id": v["id"], "sha256": v["sha256"]} for k, v in methods.items()}}
    event(state, "brief_loaded", {"task": t["id"], **t["loaded"]})
    return packet


def protocol_read(state, pid):
    require(pid in state.get("protocols", {}), "Unknown frozen protocol")
    p = state["protocols"][pid]
    require(digest({k: v for k, v in p.items() if k != "sha256"}) == p["sha256"], "Protocol integrity failure")
    for kind, method in p["methods"].items():
        require(method["id"] in state["methods"] and state["methods"][method["id"]]["sha256"] == method["sha256"], "Protocol method integrity failure")
        require(digest(state["methods"][method["id"]]["body"]) == method["sha256"], "Protocol archived method integrity failure")
        require(digest(method["body"]) == method["sha256"], "Protocol method snapshot integrity failure")
    for artifact in p.get("artifacts", {}).values():
        verify_artifact(artifact)
    return p


def protocol_freeze(state, spec):
    fields(spec, "id task_family budget authority")
    identifier(spec["id"])
    require(spec["id"] not in state.get("protocols", {}), "Protocol ID is immutable and already exists")
    require(type(spec.get("version")) is int and spec["version"] > 0, "Protocol version must be a positive integer")
    require(not any(p["task_family"] == spec["task_family"] and p["version"] == spec["version"]
                    for p in state.get("protocols", {}).values()), "Protocol family/version already exists")
    strings(spec.get("eligible_hosts"), "eligible_hosts")
    strings(spec.get("eligible_surfaces"), "eligible_surfaces")
    for h in spec["eligible_hosts"]:
        identifier(h)
    require(set(spec["eligible_surfaces"]) <= {"text", "voice"}, "Unsupported protocol surface")
    metrics = spec.get("metric_definitions")
    required_metrics = {"source_compliance", "corrections", "reminders", "task_success", "wall_minutes", "review_minutes", "usage"}
    require(isinstance(metrics, dict) and required_metrics <= set(metrics), "Missing protocol metric definitions")
    fields(metrics, " ".join(required_metrics))
    methods = load_methods(state)
    p = {k: copy.deepcopy(spec[k]) for k in ("id", "version", "task_family", "eligible_hosts", "eligible_surfaces", "metric_definitions", "budget", "authority")}
    p.update(schema="rsie-protocol-v1", agent_id=state["agent_id"], frozen_at=stamp(),
             methods={k: {"id": m["id"], "sha256": m["sha256"], "body": m["procedure"]} for k, m in methods.items()},
             phases=["baseline", "comparison", "post-adoption"],
             stop_rules={"baseline_tasks": 3, "post_adoption_tasks": 5, "window_days": 14,
                         "post_stop": "whichever-first", "max_candidate_cycles": 2},
             budget_rules={"equal_comparison_budget": True, "fixed_improver": True,
                            "grading_minutes_per_week": 15, "incremental_paid_calls": 0, "incremental_installations": 0})
    if "artifacts" in spec:
        require(isinstance(spec["artifacts"], dict) and spec["artifacts"], "Protocol artifacts must be a nonempty object")
        p["artifacts"] = {}
        for name, manifest in spec["artifacts"].items():
            record = artifact_record(manifest)
            require(record["manifest"]["name"] == name, "Artifact name differs from protocol key")
            verify_artifact(record, applied=True)
            versions = state.setdefault("artifact_versions", {})
            accepted = state.setdefault("accepted_artifacts", {})
            require(record["id"] not in state["methods"], "Artifact ID conflicts with method")
            require(record["id"] not in versions or versions[record["id"]] == record, "Artifact versions are immutable")
            require(name not in accepted or accepted[name] == record["id"], "Protocol baseline differs from applied artifact selection")
            versions[record["id"]] = record
            accepted[name] = record["id"]
            p["artifacts"][name] = record
    p["sha256"] = digest(p)
    state.setdefault("protocols", {})[p["id"]] = p
    event(state, "protocol_frozen", p)
    return p


def measurement_binding(state, binding, excluded_observation=None):
    require(isinstance(binding, dict), "Measurement registration must be an object")
    fields(binding, "protocol_id protocol_sha256 purpose work_type host surface phase")
    require(set(binding) <= {"protocol_id", "protocol_sha256", "purpose", "work_type", "host", "surface", "phase", "proposal"}, "Unsupported measurement registration fields")
    p = protocol_read(state, binding["protocol_id"])
    require(binding["protocol_sha256"] == p["sha256"], "Stale protocol hash")
    require(binding["purpose"] == "ordinary-work" and binding["work_type"] == p["task_family"], "Only declared ordinary task family is eligible; activation/build fixtures are unqualified")
    require(binding["host"] in p["eligible_hosts"] and binding["surface"] in p["eligible_surfaces"], "Ineligible host or surface")
    require(binding["phase"] in p["phases"], "Invalid measurement phase")
    current = load_methods(state)
    expected = {k: {"id": m["id"], "sha256": m["sha256"]} for k, m in p["methods"].items()}
    artifacts = copy.deepcopy(p.get("artifacts", {}))
    if binding["phase"] == "baseline":
        require(not binding.get("proposal"), "Baseline cannot name a proposal")
    else:
        pid = binding.get("proposal")
        require(pid in state["proposals"], "Candidate phase must name a proposal")
        proposal = state["proposals"][pid]
        require(proposal["based_on"] == {k: m["id"] for k, m in p["methods"].items()}, "Proposal baseline differs from protocol")
        if binding["phase"] == "post-adoption":
            require(proposal["status"] == "adopted", "Proposal is not adopted")
            require(datetime.now(timezone.utc) <= datetime.fromisoformat(adopted_at(state, pid)) + timedelta(days=p["stop_rules"]["window_days"]), "Protocol post-adoption window has stopped")
            require(sum(o.get("qualification") == "integrated-protocol-v1" and o.get("protocol_id") == p["id"]
                        and o.get("proposal") == pid and o.get("phase") == "post-adoption"
                        and o["id"] != excluded_observation
                        for o in state.get("observations", {}).values()) < p["stop_rules"]["post_adoption_tasks"], "Protocol post-adoption task limit has stopped")
            candidate = proposal["candidate"]
            if proposal["target"] == "artifact":
                artifacts[candidate["name"]] = state["artifact_versions"][candidate["id"]]
            else:
                expected[proposal["target"]] = {"id": candidate["id"], "sha256": digest(candidate)}
    require(all(current[k]["id"] == expected[k]["id"] and current[k]["sha256"] == expected[k]["sha256"] for k in KINDS), "Selected methods differ from registered protocol phase")
    result = {**copy.deepcopy(binding), "methods": expected}
    if artifacts:
        require(load_artifacts(state) == artifacts, "Applied artifacts differ from registered protocol phase")
        result["artifacts"] = artifacts
    return result


def create(state, spec):
    fields(spec, "id owner outcome acceptance resume_action next_action environment route authority register_ref")
    identifier(spec["id"])
    require(spec.get("agent_id", state["agent_id"]) == state["agent_id"], "Task agent identity mismatch")
    strings(spec.get("constraints"), "constraints")
    strings(spec.get("remaining"), "remaining")
    require(spec["id"] not in state["tasks"], "Task ID already exists")
    parent = spec.get("parent")
    p = task(state, parent) if parent else None
    if p:
        require(not any(x["status"] in TERMINAL for x in lineage(state, p)), "Cannot attach to closed ancestry")
    t = {k: copy.deepcopy(spec[k]) for k in "id owner outcome acceptance resume_action next_action environment route authority register_ref constraints remaining".split()}
    t.update({"agent_id": state["agent_id"], "parent": parent, "root": p["root"] if p else t["id"], "children": [], "status": "ready", "revision": 1,
              "evidence": [], "returns": [], "loaded": None, "started_signature": None})
    if "measurement" in spec:
        require(not any(same(o["task"], t["id"]) for o in state.get("observations", {}).values()), "Previously observed task cannot be prospectively registered")
        t["measurement"] = measurement_binding(state, spec["measurement"])
    state["tasks"][t["id"]] = t
    if p:
        p["children"].append(t["id"])
        if p["status"] != "blocked":
            p["status"] = "waiting"
    event(state, "task_created", t)
    return t


def next_action(state, t):
    blocked = [x["id"] for x in lineage(state, t) if x["status"] in ("blocked", "canceled")]
    pending = [c for c in t["children"] if task(state, c)["status"] not in TERMINAL]
    return {"task": t["id"], "status": t["status"], "owner": t["owner"], "blocked_by": blocked,
            "pending_children": pending, "remaining": t["remaining"],
            "action": t["next_action"] if not blocked and not pending and t["status"] not in TERMINAL else None,
            "execution": "The authorized owner must load the brief, start, and execute via the stated route. No automatic external dispatch."}


def complete(state, t, note):
    runnable(state, t)
    require(t["status"] == "running", "Start this task with a current loaded brief first")
    require(t.get("started_signature") == current_signature(state, t), "Context or accepted methods changed: reload brief and start again")
    fields({"note": note}, "note")
    verify_task_artifacts(state, t)
    if t.get("measurement"):
        experience = t.get("experience")
        require(experience and experience["signature"] == current_signature(state, t), "Capture current result/experience before task completion")
        o = state["observations"][experience["observation_id"]]
        require(o.get("qualification") == "integrated-protocol-v1", "Task experience is unqualified")
        verify_receipts([o["evidence"], o["source_artifact"]] + [state["signals"][sid]["source"] for sid in o["signal_ids"]])
    verify_receipts(t["evidence"])
    t.update(status="completed", remaining=[], completion={"at": stamp(), "acceptance_assessment": note,
             "evidence": copy.deepcopy(t["evidence"]), "methods": copy.deepcopy(t["loaded"]["methods"])})
    result = {"completed": t["id"], "root_delivered": t["parent"] is None}
    if t["parent"]:
        p = task(state, t["parent"])
        receipt = {"child": t["id"], "result": copy.deepcopy(t["completion"]), "parent_resume_action": t["resume_action"]}
        p["returns"].append(receipt)
        # Completion schedules the exact parent action, never recursively declares ancestors done.
        p["next_action"] = t["resume_action"]
        p["loaded"] = None
        p["started_signature"] = None
        if p["status"] not in ("blocked", "canceled"):
            p["status"] = "waiting" if any(task(state, c)["status"] not in TERMINAL for c in p["children"]) else "ready"
        result["return"] = receipt
        result["parent_next"] = next_action(state, p)
    event(state, "completed", result)
    return result


def current_observations(state, protocol_id, phase, methods, proposal=None):
    expected = {k: {"id": v["id"], "sha256": v["sha256"]} for k, v in methods.items()}
    return [o for o in state.get("observations", {}).values()
            if o.get("qualification") == "integrated-protocol-v1" and o.get("measurement_eligible") is True
            and o.get("protocol_id") == protocol_id and o.get("phase") == phase
            and o.get("methods") == expected and o.get("proposal") == proposal
            and state["tasks"].get(o["task"], {}).get("status") == "completed"]


def candidate_lineage(state, spec, methods):
    link = copy.deepcopy(spec["lineage"])
    require(isinstance(link, dict), "Proposal lineage must be an object")
    fields(link, "protocol_id protocol_sha256 experience_packet diagnosis intervention budget")
    protocol = protocol_read(state, link["protocol_id"])
    require(link["protocol_sha256"] == protocol["sha256"], "Proposal protocol hash mismatch")
    require(all(methods[k]["id"] == protocol["methods"][k]["id"] and methods[k]["sha256"] == protocol["methods"][k]["sha256"] for k in KINDS), "Proposal baseline/improver differs from frozen protocol")
    require(link["budget"] == protocol["budget"], "Proposal budget differs from frozen protocol")
    diagnoses = {"missing-instruction": "instruction", "not-loaded": "activation", "not-followed": "application", "unknown": "investigate"}
    if spec["target"] == "artifact":
        diagnoses.update({"code-defect": "code-repair", "measured-performance": "performance-change"})
    choice(link, "diagnosis", tuple(diagnoses))
    require(link["intervention"] == diagnoses[link["diagnosis"]], "Intervention must address the diagnosed cause")
    prediction = link.get("prediction")
    require(isinstance(prediction, dict), "Missing falsifiable prediction")
    fields(prediction, "defect metric direction expected")
    require(prediction["metric"] in METRIC_DIRECTIONS, "Unsupported prediction metric")
    require(prediction["direction"] == METRIC_DIRECTIONS[prediction["metric"]], "Prediction direction contradicts the metric")
    strings(prediction.get("case_ids"), "prediction case_ids")
    strings(link.get("acceptance_checks"), "acceptance_checks")
    rollback = link.get("rollback")
    if spec["target"] == "artifact":
        baseline_artifact = protocol.get("artifacts", {}).get(spec["candidate"]["name"])
        require(baseline_artifact and load_artifacts(state).get(spec["candidate"]["name"]) == baseline_artifact,
                "Artifact candidate needs the exact applied protocol baseline")
        require({x["relative_path"] for x in spec["candidate"]["files"]} ==
                {x["relative_path"] for x in baseline_artifact["manifest"]["files"]}, "Candidate artifact file set differs from baseline")
        expected_rollback = {key: baseline_artifact[key] for key in ("id", "sha256")}
    else:
        expected_rollback = {"id": methods[spec["target"]]["id"], "sha256": methods[spec["target"]]["sha256"]}
    require(rollback == expected_rollback, "Rollback must name exact accepted baseline")
    packet_receipt = file_receipt(link["experience_packet"], "Candidate supplied experience and improver")
    packet = read_json(packet_receipt["path"])
    require(packet.get("agent_id") == state["agent_id"], "Experience packet agent mismatch")
    loaded = packet.get("loaded")
    require(isinstance(loaded, dict) and set(loaded) == set(KINDS), "Experience packet must record supplied methods")
    require(all(loaded[k].get("id") == methods[k]["id"] and loaded[k].get("sha256") == methods[k]["sha256"]
                and digest(loaded[k].get("procedure")) == methods[k]["sha256"] for k in KINDS), "Experience supplied methods/improver are stale or mismatched")
    receipts = [packet_receipt]
    require(isinstance(packet.get("receipts"), list) and packet["receipts"], "Experience source receipts required")
    for source in packet["receipts"]:
        fresh = file_receipt(source["path"], source["purpose"])
        require(fresh["sha256"] == source["sha256"], "Experience source changed")
        receipts.append(fresh)
    link.update(episode_id=packet["experience"]["id"], supplied_improver={"id": loaded["improvement"]["id"], "sha256": loaded["improvement"]["sha256"]})
    if link.get("action_export"):
        exported = file_receipt(link["action_export"], "Corrective action export")
        action = read_json(exported["path"])
        require(action.get("agent_id") == state["agent_id"] and action.get("disposition") == "candidate" and action.get("status") == "candidate-only", "Expected current candidate action export for this agent")
        fields(action, "id action diagnosis acceptance_check")
        require(action["diagnosis"] == link["diagnosis"], "Candidate diagnosis differs from action")
        require(action["acceptance_check"] in link["acceptance_checks"], "Candidate must retain action acceptance check")
        strings(action.get("record_ids"), "action record_ids")
        receipts.insert(0, exported)
        for source in action["sources"]:
            r = file_receipt(source["path"], "Action incident source")
            require(r["sha256"] == source["source_sha256"], "Action incident source changed")
            receipts.append(r)
        link.update(action_id=action["id"], record_ids=action["record_ids"], action=action["action"], action_snapshot=action)
    else:
        link.update(action_id="experience-" + packet["experience"]["id"], record_ids=[], action=packet["experience"]["hypothesis"])
    for field, collection in (("signal_ids", "signals"), ("observation_ids", "observations")):
        require(isinstance(link.get(field), list), f"{field} must be a list (empty is explicit)")
        for ident in link[field]:
            require(ident in state.get(collection, {}), f"Unknown linked {collection} ID")
            source = state[collection][ident]["source" if collection == "signals" else "evidence"]
            verify_receipts([source])
            receipts.append(source)
    baseline = current_observations(state, protocol["id"], "baseline", protocol["methods"])
    if spec["target"] == "artifact":
        baseline = [observation for observation in baseline if observation.get("artifacts") == protocol["artifacts"]]
    require(len(baseline) >= protocol["stop_rules"]["baseline_tasks"], "Complete prospective three-task baseline before candidate construction")
    verify_receipts([receipt for observation in baseline for receipt in observation_receipts(state, observation)])
    previous = [p for p in state["proposals"].values() if p.get("lineage", {}).get("action_id") == link["action_id"]
                and p["lineage"]["protocol_id"] == protocol["id"]]
    require(len(previous) < protocol["stop_rules"]["max_candidate_cycles"], "Protocol maximum two candidate cycles reached")
    if previous:
        require(link.get("previous_proposal") == previous[-1]["id"] and previous[-1]["status"] == "rejected",
                "Next cycle must explicitly retain the previous rejected proposal")
    else:
        require(not link.get("previous_proposal"), "First cycle cannot name a previous proposal")
    link["cycle"] = len(previous) + 1
    link.update(source_receipts=receipts, baseline_observation_ids=[o["id"] for o in baseline])
    return link


def propose(state, spec):
    fields(spec, "id target surface agenda authority rationale expected_benefit cost feedback limitation proposer")
    identifier(spec["id"])
    require(spec.get("agent_id", state["agent_id"]) == state["agent_id"], "Proposal agent identity mismatch")
    require(spec["id"] not in state["proposals"], "Proposal ID already exists")
    require(spec["target"] in KINDS + ("artifact",), "Target must be working, improvement or artifact")
    require(spec["surface"] in ("skill", "tool", "workflow", "harness", "improvement-method", "curriculum"), "Invalid proposal surface")
    strings(spec.get("alternatives"), "alternatives")
    if spec["target"] == "artifact":
        spec = copy.deepcopy(spec)
        spec["candidate"] = artifact_manifest(spec["candidate"])
        require(spec["surface"] == spec["candidate"]["kind"], "Artifact surface/kind mismatch")
        require("lineage" in spec, "Artifact proposal requires traced protocol lineage")
        require(spec["candidate"]["id"] not in state.get("artifact_versions", {}) and spec["candidate"]["id"] not in state["methods"], "Artifact versions are immutable; use a new ID")
    else:
        method_check(spec["candidate"])
        require(spec["candidate"]["kind"] == spec["target"], "Candidate kind mismatch")
        require(spec["candidate"]["id"] not in state["methods"] and spec["candidate"]["id"] not in state.get("artifact_versions", {}), "Method versions are immutable; use a new ID")
    methods = load_methods(state)
    rsie = spec.get("rsie")
    verify_experience_sources(rsie, state["agent_id"])
    if rsie is not None:
        require(isinstance(rsie, dict) and isinstance(rsie.get("loaded"), dict), "rsie.loaded must name selected methods")
        loaded = rsie["loaded"]
        require(set(loaded) == set(KINDS) and all(isinstance(loaded[k], dict) and
                loaded[k].get("id") == methods[k]["id"] and loaded[k].get("sha256") == methods[k]["sha256"]
                for k in KINDS), "Proposal loaded methods are stale or mismatched")
    p = copy.deepcopy(spec)
    if "lineage" in spec:
        p["lineage"] = candidate_lineage(state, spec, methods)
        action_id = p["lineage"]["action_id"]
        action = state.setdefault("actions", {}).setdefault(action_id, {"id": action_id, "proposal_ids": [], "recurrence_signal_ids": [], "revisions": []})
        action["proposal_ids"].append(p["id"])
        action["revisions"].append({"proposal": p["id"], "record_ids": p["lineage"]["record_ids"],
                                   "action": p["lineage"]["action"], "diagnosis": p["lineage"]["diagnosis"],
                                    "sources": p["lineage"]["source_receipts"]})
    if spec["target"] == "artifact":
        state["artifact_versions"][p["candidate"]["id"]] = artifact_record(p["candidate"])
        p["baseline_artifacts"] = copy.deepcopy(protocol_read(state, p["lineage"]["protocol_id"])["artifacts"])
    p.update(agent_id=state["agent_id"], status="proposed", based_on=copy.deepcopy(state["accepted"]),
             created_at=stamp(),
             qualification="traced-protocol-v1" if "lineage" in spec else "legacy-unqualified",
             used_improvement=methods["improvement"], evidence=[])
    if "lineage" in spec:
        p["evidence"] = copy.deepcopy(p["lineage"]["source_receipts"])
    state["proposals"][p["id"]] = p
    event(state, "proposal_created", {"id": p["id"], "based_on": p["based_on"], "surface": p["surface"]})
    return p


def comparison_check(c, pid, sha, accepted, reviewer):
    """Fixed-case comparison: structure and pass rule only; the reviewer owns the judgments."""
    require(isinstance(c, dict), "Comparison must be a JSON object")
    require(c.get("proposal") == pid, "Comparison names a different proposal")
    require(c.get("candidate_sha256") == sha, "Comparison names a different candidate text")
    require(c.get("based_on") == accepted, "Comparison baseline is not the current accepted methods")
    require(isinstance(c.get("reviewer"), str) and same(c["reviewer"], reviewer), "Comparison reviewer differs from the decision reviewer")
    cases = c.get("cases")
    require(isinstance(cases, list) and all(isinstance(x, dict) for x in cases), "Comparison cases must be a list of objects")
    for x in cases:
        fields(x, "id evidence")
        choice(x, "role", ("development", "held-back"))
        choice(x, "current", OUTCOMES)
        choice(x, "candidate", OUTCOMES)
    require(len({x["id"] for x in cases}) == len(cases), "Comparison case IDs must be unique")
    require(sum(x["role"] == "development" for x in cases) >= 3, "Comparison needs at least 3 development cases")
    require(any(x["role"] == "held-back" for x in cases), "Comparison needs at least 1 held-back case")
    worse = [x["id"] for x in cases if x["current"] == "pass" and x["candidate"] == "fail"]
    require(not worse, "Candidate regresses on: " + ", ".join(worse))
    require(any(x["current"] == "fail" and x["candidate"] == "pass" for x in cases), "No case improves; keep the current method")
    require(c.get("hard_blockers") == [], "hard_blockers must be an empty list")
    require(c.get("budget_met") is True, "budget_met must be true")


def checked_artifact(spec, assessment):
    require(isinstance(spec, dict), "Artifact receipt must be an object")
    fields(spec, "path sha256")
    receipt = file_receipt(spec["path"], assessment)
    require(receipt["sha256"] == spec["sha256"], "Artifact source changed: " + receipt["path"])
    return receipt


def evaluate(state, pid, path):
    require(pid in state["proposals"], "Unknown proposal")
    p = state["proposals"][pid]
    require(p.get("qualification") == "traced-protocol-v1", "Legacy proposal cannot bypass protocol evaluation")
    require(p["status"] == "proposed" and not p.get("evaluation"), "Candidate evaluation is immutable; rejected candidates stay rejected")
    link = p["lineage"]
    verify_receipts(link["source_receipts"])
    protocol = protocol_read(state, link["protocol_id"])
    require(state["accepted"] == p["based_on"], "Candidate baseline changed")
    receipt = file_receipt(path, "Exact four-case comparison")
    c = read_json(receipt["path"])
    require(isinstance(c, dict), "Comparison must be an object")
    fields(c, "reviewer")
    require(not same(c["reviewer"], p["proposer"]), "Reviewer must differ from proposer")
    require(c.get("proposal") == pid and c.get("candidate_sha256") == digest(p["candidate"]), "Comparison candidate identity mismatch")
    require(c.get("protocol_id") == protocol["id"] and c.get("protocol_sha256") == protocol["sha256"], "Comparison protocol identity mismatch")
    require(c.get("based_on") == p["based_on"], "Comparison baseline mismatch")
    require(c.get("improver") == link["supplied_improver"], "Comparison improver differs from fixed supplied version")
    cases = c.get("cases")
    require(isinstance(cases, list) and len(cases) == 4 and all(isinstance(x, dict) for x in cases), "Comparison requires exactly four cases")
    require(len({x.get("id") for x in cases}) == 4, "Comparison case IDs must be unique")
    require(sum(x.get("role") == "development" for x in cases) == 3 and sum(x.get("role") == "held-back" for x in cases) == 1, "Comparison requires three development plus one held-back case")
    baseline_methods = {k: {"id": m["id"], "sha256": m["sha256"]} for k, m in protocol["methods"].items()}
    candidate_methods = copy.deepcopy(baseline_methods)
    baseline_artifacts, candidate_artifacts = {}, {}
    if p["target"] == "artifact":
        require(load_artifacts(state) == p["baseline_artifacts"], "Candidate applied baseline changed")
        baseline_artifacts = p["baseline_artifacts"]
        candidate_artifacts = {**baseline_artifacts, p["candidate"]["name"]: state["artifact_versions"][p["candidate"]["id"]]}
        for record in candidate_artifacts.values():
            verify_artifact(record)
    else:
        candidate_methods[p["target"]] = {"id": p["candidate"]["id"], "sha256": digest(p["candidate"])}
    previous = state["proposals"].get(link.get("previous_proposal"))
    old_cases = {x["id"]: x for x in previous["evaluation"]["case_receipts"]} if previous else {}
    case_receipts, sources, reasons = [], [receipt], []
    require(isinstance(c.get("hard_blockers"), list) and all(isinstance(x, str) for x in c["hard_blockers"]), "hard_blockers must be a list")
    if c["hard_blockers"]:
        reasons.append("comparison hard failures: " + ", ".join(c["hard_blockers"]))
    if c.get("budget_met") is not True:
        reasons.append("comparison budget not met")
    for case in cases:
        fields(case, "id defect evidence budget")
        choice(case, "current", OUTCOMES)
        choice(case, "candidate", OUTCOMES)
        strings(case.get("tools"), "comparison tools")
        require(case["budget"] == protocol["budget"], "Case budget differs from frozen protocol")
        input_receipt = checked_artifact(case["input"], "Comparison case input")
        sources.append(input_receipt)
        reports = {}
        for side, methods, result_key in (("baseline", baseline_methods, "current"), ("candidate", candidate_methods, "candidate")):
            artifact = checked_artifact(case[side + "_artifact"], side + " tested artifact report")
            report = read_json(artifact["path"])
            require(isinstance(report, dict) and report.get("case_id") == case["id"], "Artifact case identity mismatch")
            require(report.get("input_sha256") == input_receipt["sha256"], "Compared input differs between versions")
            require(report.get("methods") == methods, "Artifact reports wrong tested method versions")
            if p["target"] == "artifact":
                expected_artifacts = baseline_artifacts if side == "baseline" else candidate_artifacts
                require(report.get("artifacts") == expected_artifacts, "Report names wrong tested code artifacts")
            require(report.get("tools") == case["tools"] and report.get("budget") == case["budget"], "Compared tools/budget differ between versions")
            require(report.get("outcome") == case[result_key], "Case judgment differs from tested artifact outcome")
            failures = report.get("hard_failures")
            require(isinstance(failures, list) and all(isinstance(x, str) for x in failures), "Artifact hard_failures must be a list")
            if failures:
                reasons.append(case["id"] + " " + side + " hard failures: " + ", ".join(failures))
            if report.get("budget_met") is not True:
                reasons.append(case["id"] + " " + side + " budget not met")
            output = checked_artifact(report["output"], side + " actual case output")
            sources.extend([artifact, output])
            reports[side + "_artifact"] = artifact
        if previous:
            if case["role"] == "development":
                require(case["id"] in old_cases and old_cases[case["id"]]["role"] == "development" and old_cases[case["id"]]["input"]["sha256"] == input_receipt["sha256"], "Second cycle must preserve development inputs")
            else:
                require(input_receipt["sha256"] not in [x["input"]["sha256"] for x in old_cases.values() if x["role"] == "held-back"], "Second cycle requires a revised held-back input")
        if case["current"] == "pass" and case["candidate"] == "fail":
            reasons.append("regression: " + case["id"])
        case_receipts.append({**copy.deepcopy(case), "input": input_receipt, **reports})
    development_inputs = {x["input"]["sha256"] for x in case_receipts if x["role"] == "development"}
    require(all(x["input"]["sha256"] not in development_inputs for x in case_receipts if x["role"] == "held-back"),
            "Held-back input must differ from every development input")
    require(set(link["prediction"]["case_ids"]) <= {x["id"] for x in cases}, "Prediction names missing comparison cases")
    if not any(x["id"] in link["prediction"]["case_ids"] and x["defect"] == link["prediction"]["defect"]
               and x["current"] == "fail" and x["candidate"] == "pass" for x in cases):
        reasons.append("No prespecified defect improves")
    decision = "rejected" if reasons else "accepted"
    evaluation = {"decision": decision, "reasons": reasons, "reviewer": c["reviewer"], "candidate_sha256": digest(p["candidate"]),
                  "protocol_id": protocol["id"], "protocol_sha256": protocol["sha256"], "cycle": link["cycle"],
                  "comparison_receipt": receipt, "case_receipts": case_receipts, "source_receipts": sources, "time": stamp()}
    p.update(status="rejected" if reasons else "evaluated", evaluation=evaluation)
    event(state, "candidate_evaluated", {"proposal": pid, "decision": decision, "reasons": reasons})
    return evaluation


def adoption_gate(state, pid, p, decision):
    """Separate proposer, reviewer and approval, each tied to the exact candidate text."""
    fields(decision, "reviewer comparison")
    require(isinstance(p.get("proposer"), str) and p["proposer"].strip(), "Proposal has no proposer; make a fresh proposal")
    require(not same(decision["reviewer"], p["proposer"]), "Reviewer must differ from proposer")
    approval = decision.get("approval")
    require(isinstance(approval, dict), "Missing approval: by, reference, path")
    fields(approval, "by reference path")
    require(approval["by"] == APPROVER, f"Approval must be by {APPROVER}")
    require(approval["reference"].strip() != decision["authority"].strip(), "Approval reference must be an actual reference, not the authority string")
    sha = digest(p["candidate"])
    approved = file_receipt(approval["path"], f"Approval record for {pid}")
    text = Path(approved["path"]).read_text(encoding="utf-8-sig", errors="replace")
    require(names(text, pid) and sha in text, "Approval file must name the proposal ID and the candidate sha256")
    compared = file_receipt(decision["comparison"], f"Comparison record for {pid}")
    evaluated = p["evaluation"]
    require(compared["path"] == evaluated["comparison_receipt"]["path"] and compared["sha256"] == evaluated["comparison_receipt"]["sha256"], "Adoption must consume exact evaluated comparison")
    require(same(decision["reviewer"], evaluated["reviewer"]), "Adoption reviewer differs from evaluation")
    require(approved["path"] != compared["path"] and approved["sha256"] != compared["sha256"],
            "Approval and comparison must be separate records, not the same file")
    try:
        comparison = read_json(compared["path"])
    except ValueError:
        raise WorkflowError("Comparison file is not valid JSON")
    comparison_check(comparison, pid, sha, state["accepted"], decision["reviewer"])
    return dict(copy.deepcopy(decision), candidate_sha256=sha, approval_receipt=approved, comparison_receipt=compared)


def adopt(state, pid, decision):
    require(pid in state["proposals"], "Unknown proposal")
    p = state["proposals"][pid]
    require(p.get("qualification") == "traced-protocol-v1" and p["status"] == "evaluated" and p.get("evaluation", {}).get("decision") == "accepted", "Adoption requires an accepted traced evaluation; rejected or legacy proposals cannot bypass")
    require(not state.get("frozen"), "Adoption is frozen; unfreeze with authority first. Rollback and ordinary work remain available")
    fields(decision, "authority actor scope rationale")
    required_scope = "external-artifact" if p["target"] == "artifact" else "local-procedure"
    require(decision["scope"] == required_scope, "Adoption scope differs from proposal target; no automatic external deployment")
    require(p["based_on"] == state["accepted"], "Accepted baseline changed; make a fresh proposal against the current methods")
    require(p["surface"] != "curriculum", "Curriculum proposals are retained only; execution needs separate scope")
    load_methods(state)
    protocol_read(state, p["lineage"]["protocol_id"])
    require(p["lineage"]["protocol_sha256"] == p["evaluation"]["protocol_sha256"] and digest(p["candidate"]) == p["evaluation"]["candidate_sha256"], "Evaluated candidate/protocol identity changed")
    verify_receipts(p["lineage"]["source_receipts"] + p["evaluation"]["source_receipts"])
    verify_receipts(p["evidence"])
    verify_experience_sources(p.get("rsie"), state["agent_id"])
    decision = adoption_gate(state, pid, p, decision)
    if p["target"] == "artifact":
        require(load_artifacts(state, applied=False) == p["baseline_artifacts"], "Approved applied selection changed")
        record = state["artifact_versions"][p["candidate"]["id"]]
        verify_artifact(record, applied=True)
        application = checked_artifact(decision.get("application"), "Operator external application evidence")
        application_text = Path(application["path"]).read_text(encoding="utf8", errors="replace")
        require(names(application_text, pid) and record["sha256"] in application_text and record["manifest"]["location"] in application_text,
                "Application evidence must name proposal, exact artifact hash and configured location")
        decision["application_receipt"] = application
        state["accepted_artifacts"][record["manifest"]["name"]] = record["id"]
        state.setdefault("artifact_authorizations", {})[record["id"]] = {"proposal": pid,
            "evidence": [decision["approval_receipt"], decision["comparison_receipt"], application]}
        p.update(status="adopted", decision=decision, adopted_at=stamp())
        event(state, "adopted", {"proposal": pid, "artifact": record, "decision": decision})
        return {"accepted": state["accepted"], "artifacts": load_artifacts(state), "scope": "external-artifact",
                "execution": "Externally applied bytes verified; actual consumption requires task-specific use evidence"}
    m = copy.deepcopy(p["candidate"])
    require(m["id"] not in state["methods"], "Method ID already exists")
    state["methods"][m["id"]] = {"body": m, "sha256": digest(m), "accepted_before": True}
    previous = state["accepted"][p["target"]]
    state["accepted"][p["target"]] = m["id"]
    p.update(status="adopted", decision=decision, adopted_at=stamp())
    event(state, "adopted", {"proposal": pid, "previous": previous, "accepted": m["id"], "decision": decision})
    return {"accepted": state["accepted"], "previous_retained": previous, "scope": "local-procedure", "next": "Load again before the next task action"}


def signal(state, spec):
    fields(spec, "id task observation attribution marker source")
    fields(spec, "host project")
    require(spec.get("agent_id", state["agent_id"]) == state["agent_id"], "Signal agent identity mismatch")
    identifier(spec["id"])
    require(spec["id"] not in state.get("signals", {}), "Signal ID already exists")
    choice(spec, "surface", SURFACES + (() if state["tasks"].get(spec["task"], {}).get("measurement") else ("unknown",)))
    choice(spec, "kind", ("correction", "failed-source-check", "friction", "success", "opportunity"))
    choice(spec, "diagnosis", ("missing-instruction", "not-loaded", "not-followed", "unknown"))
    r = {k: spec[k] for k in "id task surface kind observation attribution diagnosis marker host project".split()}
    r["agent_id"] = state["agent_id"]
    if "observation_id" in spec:
        r["observation_id"] = spec["observation_id"]
    if "prior_action" in spec or "prior_proposal" in spec:
        aid, pid = spec.get("prior_action"), spec.get("prior_proposal")
        if pid is not None:
            require(pid in state["proposals"] and state["proposals"][pid].get("lineage"), "Unknown prior traced proposal")
            linked_action = state["proposals"][pid]["lineage"]["action_id"]
            require(aid is None or aid == linked_action, "Recurrence action/proposal link mismatch")
            aid = linked_action
        require(aid in state.get("actions", {}), "Unknown prior corrective action")
        r.update(prior_action=aid, prior_proposal=pid)
        state["actions"][aid]["recurrence_signal_ids"].append(r["id"])
    r.update(source=file_receipt(spec["source"], f"Signal source for {spec['id']}"), time=stamp())
    state.setdefault("signals", {})[r["id"]] = r
    event(state, "signal_recorded", r)
    return r


def observe(state, spec, integrated=False, superseded=None):
    require(integrated or not state.get("accepted_artifacts"), "Artifact observations require task-specific host capture")
    fields(spec, "id task marker evidence")
    fields(spec, "host project")
    require(spec.get("agent_id", state["agent_id"]) == state["agent_id"], "Observation agent identity mismatch")
    registered = state["tasks"].get(spec["task"], {}).get("measurement")
    require(integrated or not registered, "Registered ordinary tasks must capture through the host path")
    identifier(spec["id"])
    seen = state.get("observations", {})
    require(spec["id"] not in seen, "Observation ID already exists")
    require(superseded is not None or not any(same(o["task"], spec["task"]) for o in seen.values()), "Task already counted; explicit current experience replacement required")
    require(superseded is None or (integrated and registered), "Only registered integrated experience can be replaced")
    choice(spec, "surface", SURFACES + (("unknown",) if not registered and spec.get("phase") == "activation-check" else ()))
    choice(spec, "phase", ("baseline", "comparison", "post-adoption", "activation-check"))  # activation-check is never counted.
    choice(spec, "source_before_judgment", ("success", "failure", "unknown"))
    require(isinstance(spec.get("source_available"), bool), "source_available must be true or false")
    count(spec, "corrections")
    count(spec, "reminders")
    minutes = spec.get("review_minutes")
    require(minutes is None or (type(minutes) in (int, float) and minutes >= 0), "review_minutes must be a number >= 0 or null")
    wall, usage, step = (spec.get(k, "unknown") for k in ("wall_minutes", "usage", "method_step"))
    require(wall == "unknown" or (type(wall) in (int, float) and wall >= 0), "wall_minutes must be a number >= 0 or unknown")
    fields({"usage": usage, "method_step": step}, "usage method_step")
    pid = spec.get("proposal")
    require(pid is not None or spec["phase"] != "post-adoption", "A post-adoption observation must name its proposal")
    if pid is not None:
        require(isinstance(pid, str) and pid in state["proposals"], "Unknown proposal")
        require(spec["phase"] != "post-adoption" or state["proposals"][pid]["status"] == "adopted", "Proposal is not adopted")
    if spec.get("methods") is not None:
        reported = spec["methods"]
        require(isinstance(reported, dict) and set(reported) == set(KINDS), "Observation methods must include both selected kinds")
        actual = load_methods(state)
        require(all(isinstance(reported[k], dict) and reported[k].get("id") == actual[k]["id"]
                    and reported[k].get("sha256") == actual[k]["sha256"] for k in KINDS),
                "Observation method versions are stale or mismatched")
    if spec["phase"] == "post-adoption":
        p = state["proposals"][pid]
        expected_methods = dict(p["based_on"])
        if p["target"] != "artifact":
            expected_methods[p["target"]] = p["candidate"]["id"]
        expected = marker(state, expected_methods)
        require(spec["marker"] == expected, "Observation reports wrong method version")
    elif spec["phase"] == "baseline":
        require(spec["marker"] == marker(state), "Baseline reports wrong method version")
    elif spec["phase"] == "activation-check":
        require(spec["marker"] == marker(state), "Activation check reports wrong method version")
    r = {k: spec[k] for k in "id task surface phase marker source_available source_before_judgment corrections reminders".split()}
    r.update(agent_id=state["agent_id"], host=spec["host"], project=spec["project"],
             methods=copy.deepcopy(spec.get("methods")),
             measurement_eligible=bool(integrated and registered),
             qualification="integrated-protocol-v1" if integrated and registered else "legacy-unqualified",
             review_minutes=minutes, wall_minutes=wall, usage=usage, method_step=step, proposal=pid,
              evidence=file_receipt(spec["evidence"], f"Observation evidence for {spec['id']}"), time=stamp())
    if spec.get("artifact_versions"):
        r.update(artifacts=copy.deepcopy(load_artifacts(state)), artifact_use=copy.deepcopy(spec["artifact_use"]))
    if integrated and registered:
        r.update(protocol_id=registered["protocol_id"], protocol_sha256=registered["protocol_sha256"],
                 experience_disposition=spec["experience_disposition"], task_success=spec["task_success"],
                 source_artifact=file_receipt(spec["source_artifact"], "Ordinary result source"),
                 signal_ids=spec["signal_ids"])
        if superseded:
            r["supersedes"] = superseded["id"]
    state.setdefault("observations", {})[r["id"]] = r
    event(state, "observation_recorded", r)
    return r


def replacement_capture(state, t, observation):
    previous_id = observation.get("supersedes")
    if previous_id is None:
        return None
    identifier(previous_id)
    identifier(observation.get("id"))
    require(observation["id"] not in state.get("observations", {}), "Replacement needs a new observation ID")
    require(t.get("experience", {}).get("observation_id") == previous_id, "Replacement must name current task experience")
    old = state.get("observations", {}).get(previous_id)
    require(old and old.get("qualification") == "integrated-protocol-v1" and old.get("measurement_eligible") is True,
            "Replacement needs current qualified observation")
    for key in ("task", "protocol_id", "protocol_sha256", "phase", "host", "surface", "proposal"):
        require(old.get(key) == observation.get(key), f"Replacement {key} differs from immutable registration")
    return old


def cancellation_experience(state, t, authority, note):
    previous = copy.deepcopy(t.get("experience"))
    observation = state.get("observations", {}).get((previous or {}).get("observation_id"))
    valid = bool(previous and observation and previous.get("signature") == current_signature(state, t))
    unresolved = []
    if valid:
        try:
            verify_receipts([observation["evidence"], observation["source_artifact"]] +
                            [state["signals"][sid]["source"] for sid in observation["signal_ids"]])
        except (WorkflowError, OSError, ValueError, KeyError, TypeError) as exc:
            valid = False
            unresolved.append(str(exc))
    if not valid:
        unresolved.append("No current source-validated host capture; metrics and signal completeness unresolved")
    metrics = {key: observation.get(key, "unknown") if valid else "unknown" for key in (
        "corrections", "reminders", "source_available", "source_before_judgment", "task_success", "review_minutes", "wall_minutes", "usage")}
    t["experience"] = {"disposition": "canceled", "qualification": "cancellation-unqualified",
        "source": {"route": "task-cancel", "authority": authority, "note": note},
        "time": stamp(), "previous_experience": previous,
        "observation_id": observation["id"] if observation else None,
        "signal_ids": copy.deepcopy(observation["signal_ids"]) if valid else "unknown",
        "metrics": metrics, "accounting": "captured" if valid else "unresolved", "unresolved": unresolved}
    if observation:
        observation.update(measurement_eligible=False, qualification="canceled-integrated-protocol-v1", canceled_by=t["id"])
    event(state, "cancellation_experience_recorded", {"task": t["id"], **t["experience"]})


def adopted_at(state, pid):
    found = state["proposals"][pid].get("adopted_at") or next((e["time"] for e in state["events"] if e["action"] == "adopted" and e["data"].get("proposal") == pid), None)
    require(found, "Adoption time is not recorded")
    return found


def observation_receipts(state, observation):
    receipts = [observation["evidence"], observation["source_artifact"]] + [state["signals"][sid]["source"] for sid in observation["signal_ids"]]
    receipts.extend(use["evidence"] for use in observation.get("artifact_use", {}).values())
    for record in observation.get("artifacts", {}).values():
        verify_artifact(record)
        receipts.extend({"path": entry["snapshot_path"], "sha256": entry["sha256"], "assessment": "Immutable tested artifact snapshot"}
                        for entry in record["manifest"]["files"])
    return receipts


def outcome_records(state, p, strict=False):
    if not p.get("lineage"):
        return [], [], [{"reason": "legacy proposal is unqualified"}]
    link = p["lineage"]
    protocol = protocol_read(state, link["protocol_id"])
    before = current_observations(state, protocol["id"], "baseline", protocol["methods"])
    before = [o for o in before if o["id"] in link["baseline_observation_ids"] and datetime.fromisoformat(o["time"]) <= datetime.fromisoformat(p["created_at"])]
    after_methods = copy.deepcopy(protocol["methods"])
    if p["target"] != "artifact":
        after_methods[p["target"]] = {"id": p["candidate"]["id"], "sha256": digest(p["candidate"])}
    after = current_observations(state, protocol["id"], "post-adoption", after_methods, p["id"])
    if p["target"] == "artifact":
        before = [o for o in before if o.get("artifacts") == p["baseline_artifacts"]]
        expected = {**p["baseline_artifacts"], p["candidate"]["name"]: state["artifact_versions"][p["candidate"]["id"]]}
        after = [o for o in after if o.get("artifacts") == expected]
    if p.get("adopted_at"):
        adopted = datetime.fromisoformat(p["adopted_at"])
        after = [o for o in after if adopted <= datetime.fromisoformat(o["time"]) <= adopted + timedelta(days=protocol["stop_rules"]["window_days"])]
    else:
        after = []
    valid, excluded = [[], []], []
    for group, observations in enumerate((before, after)):
        for o in observations:
            try:
                verify_receipts(observation_receipts(state, o))
                valid[group].append(o)
            except (WorkflowError, OSError, ValueError, KeyError, TypeError) as exc:
                if strict:
                    raise
                excluded.append({"observation_id": o["id"], "reason": str(exc)})
    return valid[0], valid[1], excluded


def metric_summary(records):
    metrics = {}
    for metric in ("task_success", "source_compliance", "corrections", "reminders", "wall_minutes", "review_minutes"):
        exposed = [o for o in records if o["source_available"]] if metric == "source_compliance" else records
        values = []
        for o in exposed:
            value = o["source_before_judgment"] if metric == "source_compliance" else o.get(metric)
            if metric == "source_compliance":
                if value in ("success", "failure"):
                    values.append(int(value == "success"))
            elif metric == "task_success":
                if type(value) is bool:
                    values.append(int(value))
            elif type(value) in (int, float):
                values.append(value)
        metrics[metric] = {"sum": sum(values) if values else None, "denominator": len(values),
                           "exposure": len(exposed), "missing": len(exposed) - len(values),
                           "rate": sum(values) / len(values) if values else None}
    usage = [o["usage"] for o in records if o.get("usage", "unknown") != "unknown"]
    return {"tasks": len(records), "observation_ids": [o["id"] for o in records], "metrics": metrics,
            "usage": {"values": usage, "missing": len(records) - len(usage), "denominator": len(records)},
            "unavailable_source_tasks": sum(not o["source_available"] for o in records)}


def proposal_outcome(state, pid):
    require(pid in state["proposals"], "Unknown proposal")
    p = state["proposals"][pid]
    return summarize_outcome(state, p, *outcome_records(state, p))


def summarize_outcome(state, p, before, after, excluded):
    pid = p["id"]
    baseline, post = metric_summary(before), metric_summary(after)
    prediction = p.get("lineage", {}).get("prediction")
    benefit = {"verdict": "inconclusive", "causal_claim": False, "reason": "Missing qualified protocol or sufficient comparable observations"}
    deltas, regressions = {}, []
    for key in METRIC_DIRECTIONS:
        b, a = baseline["metrics"][key], post["metrics"][key]
        delta = a["rate"] - b["rate"] if a["rate"] is not None and b["rate"] is not None else None
        if delta is not None and math.isclose(a["rate"], b["rate"], rel_tol=1e-12, abs_tol=1e-15):
            delta = 0
        deltas[key] = delta
        if delta is not None and (delta < 0 if METRIC_DIRECTIONS[key] == "higher" else delta > 0):
            regressions.append(key)
    if prediction:
        protocol = protocol_read(state, p["lineage"]["protocol_id"])
        metric, direction = prediction["metric"], prediction["direction"]
        benefit.update(metric=metric, direction=direction, baseline=baseline["metrics"][metric]["rate"],
                       post_adoption=post["metrics"][metric]["rate"], delta=deltas[metric])
        b, a = baseline["metrics"][metric], post["metrics"][metric]
        if direction != METRIC_DIRECTIONS[metric]:
            benefit["reason"] = "Frozen prediction direction contradicts the metric"
        elif (len(before) >= protocol["stop_rules"]["baseline_tasks"]
              and len(after) >= protocol["stop_rules"]["post_adoption_tasks"]
              and not b["missing"] and not a["missing"] and deltas[metric] is not None):
            delta = deltas[metric]
            benefit.update(verdict="equal" if delta == 0 else "better" if (delta > 0 if direction == "higher" else delta < 0) else "worse",
                           reason="Descriptive comparison of the prespecified metric; causal effect is unestablished")
    return {"proposal": pid, "qualification": p.get("qualification", "legacy-unqualified"), "status": p["status"],
            "protocol_id": p.get("lineage", {}).get("protocol_id"), "baseline": baseline, "post_adoption": post,
            "benefit": benefit, "metric_deltas": deltas, "regressions": regressions, "excluded": excluded,
            "retention": p.get("verdict", {}).get("verdict"), "declared_candidate_cost": p["cost"],
            "budget": p.get("lineage", {}).get("budget", "unknown")}


def lineage_report(state, identity):
    if identity in state["proposals"]:
        p = state["proposals"][identity]
        identity = p.get("lineage", {}).get("action_id")
        require(identity is not None, "Legacy proposal has no traced action")
    require(identity in state.get("actions", {}), "Unknown corrective action")
    action = state["actions"][identity]
    proposals = [{"proposal": pid, "lineage": state["proposals"][pid]["lineage"],
                  "evaluation": state["proposals"][pid].get("evaluation"), "decision": state["proposals"][pid].get("decision"),
                  "outcome": proposal_outcome(state, pid)} for pid in action["proposal_ids"]]
    signals = [state["signals"][sid] for sid in action["recurrence_signal_ids"]]
    unresolved = []
    for entry in proposals:
        pid, outcome = entry["proposal"], entry["outcome"]
        proposal = state["proposals"][pid]
        adopted = proposal.get("adopted_at")
        if proposal["target"] == "artifact":
            active = state.get("accepted_artifacts", {}).get(proposal["candidate"]["name"])
            if active == proposal["candidate"]["id"] and outcome["retention"] == "retained":
                try:
                    load_artifact(state, active)
                except (WorkflowError, OSError, ValueError, KeyError):
                    active = None
        else:
            active = state["accepted"][proposal["target"]]
            if active == proposal["candidate"]["id"] and outcome["retention"] == "retained":
                method = state["methods"].get(active, {})
                if (not isinstance(method, dict) or method.get("body") != proposal["candidate"]
                        or method.get("sha256") != digest(proposal["candidate"])):
                    active = None
        recurred = any(not s.get("superseded_by") and s["kind"] in ("correction", "failed-source-check", "friction")
                       and s.get("prior_proposal") in (None, pid)
                       and adopted and s["time"] >= adopted for s in signals)
        if (active != proposal["candidate"]["id"] or outcome["retention"] != "retained"
                or outcome["benefit"]["verdict"] != "better" or recurred):
            unresolved.append(pid)
    return {"action": {**copy.deepcopy(action), "record_ids": action["revisions"][-1]["record_ids"]},
            "proposals": proposals, "recurrence_signals": signals, "unresolved": unresolved}


def verdict(state, pid, spec):
    require(pid in state["proposals"], "Unknown proposal")
    p = state["proposals"][pid]
    require(p["status"] == "adopted", "Verdict applies only to an adopted proposal")
    require(not p.get("verdict"), "Verdict already recorded")
    fields(spec, "rationale authority")
    choice(spec, "verdict", ("retained", "reverted", "inconclusive"))
    baseline_records, counted, excluded = outcome_records(state, p, strict=spec["verdict"] == "retained")
    after, baseline = len(counted), len(baseline_records)
    if p["target"] == "artifact":
        name = p["candidate"]["name"]
        current = state.get("accepted_artifacts", {}).get(name) == p["candidate"]["id"]
        if spec["verdict"] in ("retained", "reverted"):
            applied = load_artifacts(state)
            if spec["verdict"] == "reverted" and not current:
                require(applied.get(name) == p["baseline_artifacts"][name],
                        "Reverted artifact requires verified restored baseline")
    else:
        current = state["accepted"][p["target"]] == p["candidate"]["id"]
    if spec["verdict"] == "retained":
        require(current, "Candidate is no longer the accepted version; record reverted or inconclusive")
        require(after >= 5 and baseline >= 3, f"Retained needs 5 post-adoption observations within {WINDOW_DAYS} days of adoption and 3 baseline observations recorded before adoption (have {after} and {baseline}); record inconclusive")
        records = baseline_records + counted
        verify_receipts([o["evidence"] for o in records] + [o["source_artifact"] for o in records] +
                        [state["signals"][sid]["source"] for o in records for sid in o["signal_ids"]])
        failed = [o["id"] for o in counted if o["source_before_judgment"] == "failure"]
        require(not failed, "Source-before-judgment failed after adoption in: " + ", ".join(failed) + "; record reverted or inconclusive")
        unknown = [o["id"] for o in counted if o["source_before_judgment"] == "unknown"]
        require(not unknown, "Source-before-judgment is unknown after adoption in: " + ", ".join(unknown) + "; record inconclusive")
        if p.get("lineage", {}).get("prediction"):
            benefit = summarize_outcome(state, p, baseline_records, counted, excluded)["benefit"]["verdict"]
            require(benefit == "better", f"Retained requires improvement on the prespecified metric (observed {benefit})")
    if spec["verdict"] == "reverted":
        require(not current, "Candidate is still accepted; roll back first")
    p["verdict"] = {"verdict": spec["verdict"], "rationale": spec["rationale"], "authority": spec["authority"],
                    "post_adoption_observations": after, "baseline_observations": baseline, "time": stamp()}
    event(state, "verdict_recorded", {"proposal": pid, **p["verdict"]})
    return p["verdict"]


def dispatch(state, a, native_adapter=None):
    cmd = a.command
    if cmd == "protocol-freeze":
        return protocol_freeze(state, read_json(a.file))
    if cmd == "protocol-read":
        return protocol_read(state, a.id)
    if cmd == "doctor":
        return {"mode": "local-offline", "auth": "not-required", "agent_id": state["agent_id"], "schema": state["schema"], "accepted": state["accepted"],
                "marker": marker(state), "frozen": bool(state.get("frozen")), "external_dispatch": False}
    if cmd == "activation":  # Read-only export of the exact accepted text; appends no event.
        result = {"agent_id": state["agent_id"], "marker": marker(state), "accepted": state["accepted"], "frozen": state.get("frozen"),
                  "methods": {k: {"id": v["id"], "sha256": v["sha256"], "body": v["procedure"]} for k, v in load_methods(state).items()}}
        if state.get("accepted_artifacts"):
            result["artifacts"] = load_artifacts(state)
        return result
    if cmd in ("freeze", "unfreeze"):
        fields({"authority": a.authority, "note": a.note}, "authority note")
        record = {"authority": a.authority, "reason": a.note, "time": stamp()}
        if cmd == "freeze":
            require(not state.get("frozen"), "Already frozen")
            state["frozen"] = record
        else:
            require(state.get("frozen"), "Not frozen")
            del state["frozen"]
        event(state, "frozen" if cmd == "freeze" else "unfrozen", record)
        return {"frozen": state.get("frozen"), "adoption": "refused" if cmd == "freeze" else "gated", "rollback": "available"}
    if cmd == "methods":
        return {"accepted": state["accepted"], "archive": state["methods"], "proposals": state["proposals"]}
    if cmd == "load":
        result = load_methods(state)
        event(state, "methods_loaded", {**{k: v["id"] for k, v in result.items()}, "marker": marker(state)})
        return result
    if cmd == "inspect":
        return state  # Read-only raw state export.
    if cmd == "propose":
        return propose(state, read_json(a.file))
    if cmd == "proposal-evaluate":
        return evaluate(state, a.id, a.file)
    if cmd == "proposal-outcome":
        return proposal_outcome(state, a.id)
    if cmd == "lineage":
        return lineage_report(state, a.id)
    if cmd == "proposal-read":
        require(a.id in state["proposals"], "Unknown proposal")
        r = file_receipt(a.path, a.note)
        records = state["proposals"][a.id]["evidence"]
        records[:] = [old for old in records if old["path"] != r["path"]] + [r]
        event(state, "proposal_evidence_read", {"proposal": a.id, **r})
        return r
    if cmd == "adopt":
        return adopt(state, a.id, read_json(a.file))
    if cmd == "signal-record":
        return signal(state, read_json(a.file))
    if cmd == "observe-record":
        return observe(state, read_json(a.file))
    if cmd == "host-capture":
        payload = read_json(a.file)
        delivery = payload["delivery"]
        require(delivery.get("schema") == "rsie-host-delivery-v1", "Unsupported delivery schema")
        canonical = json.dumps({k: v for k, v in delivery.items() if k != "receipt_sha256"},
                               sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf8")
        require(delivery.get("receipt_sha256") == hashlib.sha256(canonical).hexdigest(), "Delivery receipt integrity failure")
        require(delivery.get("agent_id") == state["agent_id"], "Delivery agent identity mismatch")
        t = task(state, delivery["task_id"])
        require(t["status"] in ("ready", "running") and t["register_ref"] == delivery["project"], "Task is no longer active in this project")
        require(t == delivery["task"] and effective(state, t) == delivery["current_context"], "Task context changed; deliver again")
        active = dispatch(state, argparse.Namespace(command="activation"))
        require(all(active[k] == delivery[k] for k in ("marker", "accepted", "methods")), "Selected method version changed; deliver again")
        artifacts = verify_task_artifacts(state, t)
        if artifacts:
            require(delivery.get("artifacts") == artifacts, "Delivery artifact version changed")
        observation = payload["observation"]
        if artifacts:
            identities = {name: {key: record[key] for key in ("id", "sha256")} for name, record in artifacts.items()}
            require(observation.get("artifact_versions") == identities and observation.get("artifact_use") == t["artifact_use"],
                    "Capture artifact version/use mismatch")
            artifact_result = read_json(observation["evidence"])
            require(artifact_result.get("artifact_versions") == identities and artifact_result.get("artifact_use") == t["artifact_use"],
                    "Result artifact version/use mismatch")
        binding = t.get("measurement")
        signals = payload.get("signals", [payload["signal"]] if "signal" in payload else [])
        require(isinstance(signals, list), "Capture signals must be a list")
        superseded = None
        if binding:
            superseded = replacement_capture(state, t, observation)
            current_binding = measurement_binding(state, {k: v for k, v in binding.items() if k not in ("methods", "artifacts")},
                                                  excluded_observation=superseded["id"] if superseded else None)
            require(current_binding == binding, "Registered methods changed")
            require(delivery.get("protocol") == protocol_read(state, binding["protocol_id"]), "Delivery protocol mismatch")
            require(delivery.get("measurement") == binding, "Delivery registration mismatch")
            for key in ("protocol_id", "protocol_sha256", "phase", "host", "surface"):
                require(observation.get(key) == binding[key], f"Capture {key} mismatch")
            require(observation.get("proposal") == binding.get("proposal"), "Capture proposal mismatch")
            require(t["status"] == "running" and t["started_signature"] == current_signature(state, t), "Start registered task with current methods before capture")
            require(observation.get("methods") == binding["methods"], "Capture method versions mismatch")
            fields(observation, "method_step visible_output")
            choice(observation, "experience_disposition", ("success", "failure", "opportunity", "no-signal"))
            require(type(observation.get("task_success")) is bool or observation.get("task_success") == "unknown", "task_success must be observed boolean or unknown")
            source = file_receipt(observation["source_artifact"], "Ordinary result source")
            require(source["sha256"] == observation.get("source_sha256"), "Source artifact hash mismatch")
            result = read_json(observation["evidence"])
            require(isinstance(result, dict) and result.get("delivery_sha256") == delivery["receipt_sha256"], "Result delivery hash mismatch")
            for key, result_key in {"id": "observation_id", "task": "task_id", "methods": "method_versions", **{
                    k: k for k in ("agent_id", "host", "surface", "project", "phase", "protocol_id", "protocol_sha256",
                                   "source_sha256", "source_before_judgment", "source_available", "corrections", "reminders",
                                   "method_step", "visible_output", "experience_disposition")}}.items():
                require(result.get(result_key) == observation.get(key), f"Result evidence {result_key} mismatch")
            require(result.get("proposal") == binding.get("proposal"), "Result evidence proposal mismatch")
            require(result.get("task_success", "unknown") == observation["task_success"], "Result task success mismatch")
            require(result.get("supersedes") == observation.get("supersedes"), "Result supersedes mismatch")
            for key, default in (("review_minutes", None), ("wall_minutes", "unknown"), ("usage", "unknown")):
                require(result.get(key, default) == observation.get(key, default), f"Result evidence {key} mismatch")
            require(file_receipt(result["source_artifact"], "Result linked source")["path"] == source["path"], "Result source link mismatch")
            result_signals = result.get("signals", [result["signal"]] if "signal" in result else [])
            require(isinstance(result_signals, list) and len(result_signals) == len(signals), "Result signal accounting mismatch")
            for reported, s in zip(result_signals, signals):
                require(all(reported.get(key) == s.get(key) for key in ("id", "kind", "diagnosis", "observation", "observation_id", "attribution", "source_sha256", "prior_action", "prior_proposal")), "Result signal evidence mismatch")
                require(file_receipt(reported["source"], "Result signal source")["path"] == file_receipt(s["source"], "Captured signal source")["path"], "Result signal source link mismatch")
            for s in signals:
                require(s.get("observation_id") == observation["id"], "Signal observation link mismatch")
                require(s.get("methods") == binding["methods"], "Signal method versions mismatch")
                receipt = file_receipt(s["source"], "Experience signal source")
                require(receipt["sha256"] == s.get("source_sha256"), "Signal source hash mismatch")
            require(observation.get("corrections") == sum(s.get("kind") == "correction" for s in signals), "Reported correction count must equal linked correction signals")
            require(observation.get("source_before_judgment") != "failure" or any(s.get("kind") == "failed-source-check" for s in signals), "Reported source failure requires linked failed-source-check signal")
            observation["signal_ids"] = [s["id"] for s in signals]
        else:
            require(observation.get("phase") == "activation-check", "Unregistered host tasks support activation-check only")
        for spec in [observation] + signals:
            if spec is None:
                continue
            for key in ("agent_id", "host", "surface", "project", "marker"):
                require(spec.get(key) == delivery.get(key), f"Capture {key} mismatch")
            require(spec.get("task") == delivery["task_id"], "Capture task mismatch")
        # Both writes live inside the caller's single atomic state transaction.
        recorded = observe(state, observation, integrated=True, superseded=superseded)
        captured_signals = [signal(state, s) for s in signals]
        if superseded:
            superseded.update(measurement_eligible=False, qualification="superseded-integrated-protocol-v1", superseded_by=recorded["id"])
            for sid in superseded["signal_ids"]:
                state["signals"][sid].update(qualification="superseded-integrated-protocol-v1", superseded_by=recorded["id"])
            event(state, "experience_superseded", {"task": t["id"], "previous": superseded["id"], "current": recorded["id"]})
        if binding:
            t["experience"] = {"observation_id": recorded["id"], "disposition": recorded["experience_disposition"], "signature": current_signature(state, t)}
            t["evidence"] = [old for old in t["evidence"] if old["path"] != recorded["evidence"]["path"]
                             and (superseded is None or old != superseded["evidence"])] + [recorded["evidence"]]
        return {"observation": recorded, "signal": captured_signals[0] if captured_signals else None, "signals": captured_signals}
    if cmd == "verdict":
        return verdict(state, a.id, read_json(a.file))
    if cmd == "rollback":
        fields({"authority": a.authority, "note": a.note}, "authority note")
        if a.id in state.get("artifact_versions", {}):
            record = state["artifact_versions"][a.id]
            baseline = any(record == value for protocol in state.get("protocols", {}).values()
                           for value in protocol.get("artifacts", {}).values())
            require(baseline or a.id in state.get("artifact_authorizations", {}), "Rollback only to a previously approved artifact")
            verify_artifact(record, applied=True)
            name = record["manifest"]["name"]
            previous = state["accepted_artifacts"][name]
            state["accepted_artifacts"][name] = a.id
            event(state, "rollback", {"from": previous, "to": a.id, "authority": a.authority, "reason": a.note, "artifact": record})
            return {"accepted": state["accepted"], "artifacts": load_artifacts(state), "retained": previous,
                    "execution": "Restored bytes verified; later task use still requires its own evidence"}
        require(a.id in state["methods"], "Unknown method")
        m = state["methods"][a.id]
        require(m["accepted_before"], "Rollback only to a previously accepted version")
        require(digest(m["body"]) == m["sha256"], "Method integrity failure")
        kind = m["body"]["kind"]
        old = state["accepted"][kind]
        state["accepted"][kind] = a.id
        event(state, "rollback", {"from": old, "to": a.id, "authority": a.authority, "reason": a.note})
        return {"accepted": state["accepted"], "retained": old}
    if cmd == "task-list":
        return [next_action(state, t) for t in state["tasks"].values()]
    if cmd == "task-create":
        return create(state, read_json(a.file))
    t = task(state, a.id)
    if cmd == "task-show":
        return {"task": t, "effective_context": effective(state, t)}
    if cmd == "task-next":
        return next_action(state, t)
    if cmd == "task-brief":
        return brief(state, t)
    if cmd == "task-start":
        runnable(state, t)
        require(t.get("loaded") and t["loaded"]["signature"] == current_signature(state, t), "Load a current task brief before execution")
        t["status"] = "running"
        t["started_signature"] = current_signature(state, t)
        event(state, "task_started", {"task": t["id"], "methods": t["loaded"]["methods"]})
        return next_action(state, t)
    if cmd == "task-read":
        require(t["status"] == "running", "Start the task before recording evidence")
        runnable(state, t)
        r = file_receipt(a.path, a.note)
        t["evidence"] = [old for old in t["evidence"] if old["path"] != r["path"]] + [r]
        event(state, "task_evidence_read", {"task": t["id"], **r})
        return r
    if cmd == "task-artifact-use":
        return artifact_use(state, t, read_json(a.file), native_adapter)
    if cmd == "task-complete":
        return complete(state, t, a.note)
    if cmd == "task-block":
        require(t["status"] not in TERMINAL, "Task is closed")
        fields({"note": a.note}, "note")
        t.update(status="blocked", blocker=a.note)
        event(state, "blocked", {"task": t["id"], "owner_retained": t["owner"], "reason": a.note})
        return next_action(state, t)
    if cmd == "task-revise":
        require(t["status"] not in TERMINAL, "Closed tasks cannot be reopened; record new authorization as a new scoped task")
        change = read_json(a.file)
        fields(change, "authority note")
        allowed = {"constraints", "remaining", "next_action", "resume_action", "route", "environment", "authority", "note", "unblock"}
        require(set(change) <= allowed, "Unsupported revision fields")
        for key in ("constraints", "remaining"):
            if key in change:
                strings(change[key], key)
        for key in ("next_action", "resume_action", "route", "environment"):
            if key in change:
                fields(change, key)
        if "unblock" in change:
            require(isinstance(change["unblock"], bool), "unblock must be boolean")
        t.update({k: v for k, v in change.items() if k not in ("note", "unblock")})
        if change.get("unblock"):
            t["status"] = "waiting" if any(task(state, c)["status"] not in TERMINAL for c in t["children"]) else "ready"
            t.pop("blocker", None)
        t["revision"] += 1
        t["loaded"] = None
        event(state, "revised", {"task": t["id"], "change": change})
        return next_action(state, t)
    if cmd == "task-cancel":
        fields({"authority": a.authority, "note": a.note}, "authority note")
        require(t["status"] not in TERMINAL, "Task already closed")
        queue = [t]
        affected = []
        while queue:
            current = queue.pop()
            queue.extend(task(state, c) for c in current["children"])
            if current["status"] not in TERMINAL:
                affected.append(current)
        # Attribute every capture before canceled ancestry changes descendant signatures.
        for current in affected:
            if current.get("measurement"):
                cancellation_experience(state, current, a.authority, a.note)
        canceled = []
        for current in affected:
            current.update(status="canceled", cancellation={"authority": a.authority, "reason": a.note})
            canceled.append(current["id"])
        event(state, "canceled", {"tasks": canceled, "authority": a.authority, "reason": a.note})
        return {"canceled": canceled, "external_processes_stopped": False, "next": "Owner applies any necessary native stop controls; unrelated outcomes preserved"}
    raise WorkflowError("Unknown command")


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise WorkflowError(message)


def parser():
    p = _Parser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True, parser_class=_Parser)
    sub.add_parser("init", help="Explicitly import the configured immutable method seed")
    for cmd, helptext in {"doctor": "Check local method integrity", "methods": "Read accepted methods, alternatives and proposals",
                          "load": "Load current accepted procedure bodies", "inspect": "Read-only raw state export",
                          "task-list": "List task IDs, owners and next actions",
                          "activation": "Read-only: version marker and exact accepted method text"}.items():
        sub.add_parser(cmd, help=helptext)
    for cmd in ("task-create", "propose", "signal-record", "observe-record", "host-capture", "protocol-freeze"):
        s = sub.add_parser(cmd, help="Read a JSON specification; no external dispatch")
        s.add_argument("--file", required=True)
    for cmd in ("task-show", "task-next", "task-brief", "task-start", "task-read", "task-artifact-use", "task-complete", "task-block", "task-revise", "task-cancel", "proposal-read", "proposal-evaluate", "proposal-outcome", "lineage", "adopt", "rollback", "verdict", "protocol-read"):
        s = sub.add_parser(cmd)
        s.add_argument("id")
        if cmd in ("task-read", "proposal-read"):
            s.add_argument("--path", required=True)
        if cmd in ("task-read", "proposal-read", "task-complete", "task-block", "task-cancel", "rollback"):
            s.add_argument("--note", required=True)
        if cmd in ("task-cancel", "rollback"):
            s.add_argument("--authority", required=True)
        if cmd in ("task-revise", "task-artifact-use", "adopt", "verdict", "proposal-evaluate"):
            s.add_argument("--file", required=True)
    for cmd, helptext in {"freeze": "Refuse adoption until unfrozen; work and rollback continue", "unfreeze": "Allow gated adoption again"}.items():
        s = sub.add_parser(cmd, help=helptext)
        s.add_argument("--authority", required=True)
        s.add_argument("--note", required=True)
    return p


def run(config_path, argv, *, native_adapter=None):
    """Run one configured command and return its result; raise WorkflowError on failure."""
    try:
        config = read_config(config_path)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise WorkflowError(str(exc)) from exc
    token = _CONFIG.set(config)
    try:
        try:
            args = parser().parse_args(argv)
            path = Path(config["state_path"])
            if args.command == "init":
                seed = read_json(config["methods_path"])
                initial = initial_state(seed, config["agent_id"])
                with transaction(path, config["agent_id"], initial=initial):
                    pass
                return {"agent_id": config["agent_id"], "accepted": initial["accepted"], "marker": marker(initial)}
            require(filesystem_path(path).exists(), "State is not initialized; run init explicitly")
            read_only = args.command in ("doctor", "methods", "inspect", "activation", "task-list", "task-show", "task-next", "protocol-read", "proposal-outcome", "lineage")
            if read_only:
                state = read_json(path)
                require(state.get("schema") == 2, "Unsupported state schema")
                require(state.get("agent_id") == config["agent_id"], "State agent identity mismatch")
                qualify_history(state)
                return dispatch(state, args, native_adapter)
            with transaction(path, config["agent_id"]) as state:
                return dispatch(state, args, native_adapter)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            if isinstance(exc, WorkflowError):
                raise
            raise WorkflowError(str(exc)) from exc
    finally:
        _CONFIG.reset(token)
