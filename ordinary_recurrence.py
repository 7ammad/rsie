"""Reopen installed correction cases from independently adjudicated ordinary Codex work.

The private ordinary-reviewed inbox is a trusted measurement input. Its producer
checks semantic relevance, independence, ordinary-work eligibility and causation.
Each receipt names the instruction ID, installation proof digest, session, rollout,
unit, expected behavior, reason, reviewer, outcome, and the exposure, request,
response and failed_outcome anchors. An anchor hashes the raw JSONL record bytes
excluding CR/LF. The reconciler verifies source identity and delivered instruction
bytes before recording the opportunity. These receipts never modify instructions.
"""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3


def sha(data):
    return hashlib.sha256(data).hexdigest()


def event_at(stream, pointer):
    offset = pointer["offset"]
    if type(offset) is not int or not 0 < offset < stream.seek(0, 2):
        raise ValueError("Expected a positive byte offset")
    stream.seek(offset - 1)
    if stream.read(1) != b"\n":
        raise ValueError("Offset is not a transcript line boundary")
    raw = stream.readline().rstrip(b"\r\n")
    if sha(raw) != pointer["sha256"]:
        raise ValueError("Transcript evidence changed")
    event = json.loads(raw)
    if event.get("type") != "response_item" or not isinstance(event.get("payload"), dict):
        raise ValueError("Expected a native response item")
    return event["payload"]


def message(payload, role):
    if payload.get("type") != "message" or payload.get("role") != role:
        raise ValueError("Unexpected message role")
    return "\n".join(part["text"] for part in payload["content"]
                     if isinstance(part, dict) and isinstance(part.get("text"), str))


def same_exchange(stream, start, end, *, allow_new_turn=False):
    stream.seek(start)
    stream.readline()
    while stream.tell() < end:
        event = json.loads(stream.readline())
        item = event.get("payload", {})
        if ((event.get("type") == "turn_context" and not allow_new_turn) or
                (event.get("type") == "response_item" and item.get("type") == "message" and
                 (item.get("role") == "user" or item.get("phase") == "final_answer"))):
            raise ValueError("Evidence crosses an owner request or final-answer boundary")

def owner_block(codex, key):
    """Read a pre-existing owner instruction for measurement only."""
    if not re.fullmatch(r"[a-z0-9-]{1,64}", key) or key.startswith("auto-"):
        raise ValueError("Invalid owner instruction ID")
    lines = (codex / "AGENTS.md").read_text(encoding="utf-8-sig").splitlines()
    start, end = f"<!-- rsie:{key} -->", f"<!-- /rsie:{key} -->"
    if lines.count(start) != 1 or lines.count(end) != 1:
        raise ValueError("Missing or ambiguous owner instruction")
    i = lines.index(start)
    if lines[i+2:i+3] != [end] or not lines[i+1].strip():
        raise ValueError("Expected a single owner instruction line")
    return "\n".join(lines[i:i+3])


def verify(doc, db, codex):
    key = doc["instruction_id"]
    if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9-]{1,64}", key):
        raise ValueError("Invalid instruction ID")
    if doc["outcome"] != "repeat" or not all(isinstance(doc[k], str) and doc[k].strip()
            for k in ("unit", "expected", "reason", "reviewer", "session")):
        raise ValueError("Expected an independently adjudicated ordinary repeat")
    from review_index import SECRET
    summary = [doc[k] for k in ("unit", "expected", "reason")]
    if any(SECRET.search(value) for value in summary) or len(json.dumps(summary).encode()) > 22000:
        raise ValueError("Provide a bounded, redacted adjudication for follow-up")
    installed = db.execute("SELECT proof, revised, state FROM installs WHERE id=?", (key,)).fetchone()
    if doc.get("instruction_origin") == "owner":
        if installed:
            raise ValueError("Owner instruction ID collides with a managed installation")
        block = owner_block(codex, key)
        if sha(block.encode()) != doc["installation_sha256"]:
            raise ValueError("Owner instruction has changed")
        rule = block.splitlines()[1]
        if SECRET.search(rule):
            raise ValueError("Owner instruction is not suitable for follow-up")
    else:
        if not installed or installed[0] != doc["installation_sha256"] or installed[2] != "installed":
            raise ValueError("No matching installed instruction")
        start, end = f"<!-- rsie:auto-{key} -->", f"<!-- /rsie:auto-{key} -->"
        lines = installed[1].decode("utf-8-sig").splitlines()
        i = lines.index(start)
        if lines.count(start) != 1 or lines[i+2:i+3] != [end]:
            raise ValueError("Cannot identify installed instruction")
        rule = lines[i+1]
        if SECRET.search(rule):
            raise ValueError("Installed instruction is not suitable for a model follow-up")
        block = "\n".join(lines[i:i+3])
    path = Path(doc["transcript"])
    permitted = [(codex / name).resolve() for name in ("sessions", "archived_sessions")]
    if not path.is_absolute() or not any(path.resolve().is_relative_to(p) for p in permitted):
        raise ValueError("Transcript outside local Codex session roots")
    names = ("exposure", "request", "response")
    anchors = [doc[name]["offset"] for name in names]
    if not anchors[0] < anchors[1] < anchors[2]:
        raise ValueError("Exposure must precede request and final answer")
    with path.open("rb") as stream:
        first = json.loads(stream.readline())
        header = first.get("payload", {})
        if (first.get("type") != "session_meta" or header.get("id") != doc["session"]
                or header.get("source") not in ("vscode", "cli") or header.get("forked_from_id")):
            raise ValueError("Expected an ordinary local interactive root session")
        exposure, request, response = [event_at(stream, doc[name]) for name in names]
        context = message(exposure, "user").replace("\r\n", "\n")
        if not context.startswith("# AGENTS.md instructions") or "\n"+block+"\n" not in "\n"+context+"\n":
            raise ValueError("Exact installed rule was not delivered before work")
        user_text = message(request, "user").strip()
        if (not user_text or user_text.startswith("# AGENTS.md instructions")
                or not message(response, "assistant").strip() or response.get("phase") != "final_answer"):
            raise ValueError("Expected an owner request and final answer")
        same_exchange(stream, anchors[1], anchors[2])
        pointer = doc["failed_outcome"]
        evidence = event_at(stream, pointer)
        if pointer["offset"] == anchors[2]:
            pass  # The reviewed final answer itself can demonstrate the failure.
        elif evidence.get("type") in {"function_call_output", "custom_tool_call_output"}:
            if not anchors[1] < pointer["offset"] < anchors[2] or not evidence.get("output"):
                raise ValueError("Expected a tool result from this opportunity")
        else:
            if pointer["offset"] <= anchors[2] or not message(evidence, "user").strip():
                raise ValueError("Expected later owner correction or observed tool result")
            same_exchange(stream, anchors[2], pointer["offset"], allow_new_turn=True)
    return (key, doc["session"], doc["request"]["sha256"]), rule


def checked_adjudication(raw, digest, identity):
    if sha(raw) != digest:
        raise ValueError("Stored adjudication changed")
    doc = json.loads(raw)
    if (doc["instruction_id"], doc["session"], doc["request"]["sha256"]) != identity:
        raise ValueError("Stored opportunity identity changed")
    return doc

def stored_measurements(db):
    after = 0
    while True:
        batch = db.execute("""SELECT e.rowid,e.instruction,e.session,e.request_sha,e.filename,e.digest,
                                     e.adjudication,v.digest,i.state,i.proof,v.baseline
                              FROM ordinary_repeats e LEFT JOIN installs i ON i.id=e.instruction
                              LEFT JOIN ordinary_followup_v1 v ON v.digest=e.digest
                              WHERE e.rowid > ? ORDER BY e.rowid LIMIT 32""", (after,)).fetchall()
        if not batch:
            return
        after = batch[-1][0]
        for row in batch:
            yield row[1:]

def reconcile_reviews(root, codex, db):
    inbox = root / "ordinary-reviewed"
    output = []
    db.execute("""CREATE TABLE IF NOT EXISTS ordinary_repeats (
        instruction TEXT NOT NULL, session TEXT NOT NULL, request_sha TEXT NOT NULL,
        filename TEXT NOT NULL UNIQUE, digest TEXT NOT NULL, adjudication BLOB NOT NULL,
        PRIMARY KEY(instruction, session, request_sha))""")
    db.execute("CREATE TABLE IF NOT EXISTS ordinary_followup_v1 (digest TEXT PRIMARY KEY, baseline TEXT NOT NULL)")
    for path in sorted(inbox.glob("*.json")):
        db.execute("BEGIN IMMEDIATE")
        try:
            raw = path.read_bytes()
            previous = db.execute("SELECT digest FROM ordinary_repeats WHERE filename=?", (path.name,)).fetchone()
            if previous and previous[0] != sha(raw):
                raise ValueError("An accepted adjudication changed")
            if not previous:
                identity, baseline = verify(json.loads(raw), db, codex)
                prior = db.execute("SELECT digest FROM ordinary_repeats WHERE instruction=? AND session=? AND request_sha=?",
                                   identity).fetchone()
                if prior and prior[0] != sha(raw):
                    raise ValueError("Conflicting adjudication for an existing opportunity")
                if not prior:
                    db.execute("INSERT INTO ordinary_repeats VALUES (?,?,?,?,?,?)",
                               (*identity, path.name, sha(raw), raw))
                db.execute("INSERT OR IGNORE INTO ordinary_followup_v1 VALUES (?,?)", (sha(raw), baseline))
            db.commit()
        except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
            db.rollback()
            output.append({"file": path.name, "error": str(exc)})
    counts = {}
    eligible = set()
    for key, session, request_sha, filename, digest, raw, certificate, state, proof, baseline in stored_measurements(db):
        identity = (key, session, request_sha)
        try:
            doc = checked_adjudication(raw, digest, identity)
        except (ValueError, KeyError, TypeError) as exc:
            output.append({"file": filename, "error": str(exc)})
            continue
        counts[key] = counts.get(key, 0) + 1
        if certificate and current_origin(doc, state, proof, baseline, codex):
            eligible.add(key)
        if certificate or state != "installed":
            continue
        db.execute("BEGIN IMMEDIATE")
        try:
            _, baseline = verify(doc, db, codex)
            eligible.add(key)
            db.execute("INSERT OR IGNORE INTO ordinary_followup_v1 VALUES (?,?)", (digest, baseline))
            db.commit()
        except (ValueError, OSError, KeyError, TypeError, IndexError, AttributeError) as exc:
            db.rollback()
            output.append({"file": filename, "followup": "withheld", "error": str(exc)})
    for key, count in sorted(counts.items()):
        output.append({"id": key, "measurement": "reopened", "priority": "escalated" if key in eligible else "withheld", "ordinary_repeats": count})
    return output


def current_origin(doc, state, proof, baseline, codex):
    if doc.get("instruction_origin") != "owner":
        return state == "installed" and proof == doc["installation_sha256"]
    if state is not None:
        return False
    try:
        block = owner_block(codex, doc["instruction_id"])
    except (ValueError, OSError):
        return False
    return sha(block.encode()) == doc["installation_sha256"] and block.splitlines()[1] == baseline


def followups(installation_root, codex=None):
    """Prioritized, reproducible cases for the existing gated trial selector."""
    database = installation_root / "installations.sqlite"
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ordinary_followup_v1'").fetchone():
            return
        rows = db.execute("""SELECT e.instruction,e.session,e.request_sha,e.adjudication,e.digest,v.baseline,i.state,i.proof
                             FROM ordinary_repeats e LEFT JOIN installs i ON i.id=e.instruction
                             JOIN ordinary_followup_v1 v ON v.digest=e.digest
                             WHERE (i.state='installed' OR i.id IS NULL) ORDER BY e.rowid""")
        for key, session, request_hash, raw, digest, baseline, state, proof in rows:
            try:
                doc = checked_adjudication(raw, digest, (key, session, request_hash))
                if not current_origin(doc, state, proof, baseline, codex or Path.home()/".codex"):
                    continue
            except (ValueError, KeyError, TypeError, OSError):
                continue  # Reconciliation reports corrupt or misattributed receipts.
            identifier = "ordinary-v1-" + sha(json.dumps([key,session,request_hash]).encode())
            # Use the adjudicated summary; keep raw chat and tool output out of trial prompts.
            case = {"id": identifier, "request": "Adjudicated deliverable: " + doc["unit"] + "\nExpected: " + doc["expected"],
                    "response": "Adjudicated outcome: " + doc["reason"],
                    "evidence": "An independent ordinary-outcome review confirmed a repeat after delivery of installed correction " + key}
            finding = {"id": identifier, "label": "other_mistake", "reason": doc["reason"],
                       "installed_baseline": baseline, "instruction_origin": doc.get("instruction_origin", "managed"),
                       "action": "Test a separate supplemental correction. Preserve the original rule."}
            yield case, finding, "ordinary-" + digest
