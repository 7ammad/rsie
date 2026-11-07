"""Apply independently attested instruction trials from a trusted local review inbox."""
import argparse
from contextlib import closing
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from ledger_intake import atomic_write
from ordinary_recurrence import reconcile_reviews


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validated(data):
    proof = json.loads(data.decode("utf-8-sig"))
    key = proof["id"]
    if not re.fullmatch(r"[a-z0-9-]{1,64}", key):
        raise ValueError("Invalid instruction ID")
    rule = proof["instruction"]
    if (not isinstance(rule, str) or not rule.strip() or len(rule) > 2000
            or any(ord(char) < 32 for char in rule) or "<!--" in rule):
        raise ValueError("Expected one plain instruction paragraph")
    if not all(isinstance(proof[k], str) and proof[k].strip()
               for k in ("proposer", "reviewer", "source")):
        raise ValueError("Missing provenance")
    if proof["reviewer"].strip().casefold() == proof["proposer"].strip().casefold():
        raise ValueError("Independent review required")
    results = {"control": [], "treated": []}
    sessions = set()
    for run in proof["runs"]:
        trace = Path(run["trace"]).read_bytes()
        if digest(trace) != run["sha256"]:
            raise ValueError("Trial trace changed")
        events = [json.loads(line) for line in trace.decode("utf-8-sig").splitlines() if line.strip()]
        if not all(isinstance(e, dict) for e in events):
            raise ValueError("Malformed trial event")
        ids = [e.get("thread_id") for e in events if e.get("type") == "thread.started"]
        if (ids != [run["session"]] or not ids[0] or ids[0] in sessions
                or events[-1].get("type") != "turn.completed" or type(run["passed"]) is not bool):
            raise ValueError("Invalid or reused trial")
        sessions.add(ids[0])
        results[run["arm"]].append(run["passed"])
    if (len(results["treated"]) < 2 or len(results["treated"]) != len(results["control"])
            or not all(results["treated"]) or results["control"].count(False) < 2):
        raise ValueError("Independent comparison did not meet the promotion threshold")
    return key, rule


def replacement(before, key, rule):
    start = f"<!-- rsie:auto-{key} -->".encode()
    end = f"<!-- /rsie:auto-{key} -->".encode()
    newline = b"\r\n" if b"\r\n" in before else b"\n"
    block = newline.join([start, rule.encode(), end])
    if start in before or end in before:
        raise ValueError("Managed block already present without matching installation")
    lines = before.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if line.rstrip(b"\r\n") == rule.encode()]
    if len(hits) > 1:
        raise ValueError("Ambiguous duplicate instruction")
    if hits:
        i = hits[0]
        depth = 0
        for line in lines[:i]:
            if line.startswith(b"<!-- rsie:auto-"):
                depth += 1
            elif line.startswith(b"<!-- /rsie:auto-"):
                depth -= 1
        if depth:
            raise ValueError("Instruction is already owned by another managed block")
        lines[i] = block + lines[i][len(rule.encode()):]
        return b"".join(lines)
    return before + newline + block + newline


def current_bytes(target):
    try:
        return target.read_bytes()
    except FileNotFoundError:
        return None


def reconcile(root, target, rollback=None):
    inbox = root / "independently-reviewed"
    inbox.mkdir(parents=True, exist_ok=True)
    output = []
    with closing(sqlite3.connect(root / "installations.sqlite", isolation_level=None)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS installs (id TEXT PRIMARY KEY, proof TEXT, "
                   "original BLOB, revised BLOB, state TEXT)")
        for path in ([None] if rollback else sorted(inbox.glob("*.json"))):
            db.execute("BEGIN IMMEDIATE")
            try:
                if rollback:
                    key = rollback
                else:
                    snapshot = path.read_bytes()
                    key, rule = validated(snapshot)
                row = db.execute("SELECT proof, original, revised, state FROM installs WHERE id=?",
                                 (key,)).fetchone()
                current = current_bytes(target)
                if rollback:
                    if not row or current not in (row[1], row[2]):
                        raise ValueError("Rollback would overwrite unrelated edits")
                    if current == row[2]:
                        if row[1] is None:
                            target.unlink()
                        else:
                            atomic_write(target, row[1])
                    db.execute("UPDATE installs SET state='rolled-back' WHERE id=?", (key,))
                    status = "rolled-back"
                else:
                    proof_hash = digest(snapshot)
                    if row and row[0] != proof_hash:
                        raise ValueError("Changed attestation requires a new ID")
                    if row and row[3] != "prepared":
                        status = row[3]
                        bounded = (f"<!-- rsie:auto-{key} -->\n{rule}\n<!-- /rsie:auto-{key} -->").encode()
                        normalized = b"\n" + b"\n".join((current or b"").splitlines()) + b"\n"
                        if status == "installed" and b"\n" + bounded + b"\n" not in normalized:
                            status = "instruction-missing"
                    else:
                        if not row:
                            after = replacement(current or b"", key, rule)
                            db.execute("INSERT INTO installs VALUES(?,?,?,?,?)",
                                       (key, proof_hash, current, after, "prepared"))
                            db.commit()
                            db.execute("BEGIN IMMEDIATE")
                            row = db.execute("SELECT proof,original,revised,state FROM installs WHERE id=?",
                                             (key,)).fetchone()
                        if row[3] == "rolled-back":
                            status = row[3]
                        else:
                            current = current_bytes(target)
                            if current not in (row[1], row[2]):
                                raise ValueError("Standing instructions changed during installation")
                            if current == row[1]:
                                target.parent.mkdir(parents=True, exist_ok=True)
                                atomic_write(target, row[2])
                            db.execute("UPDATE installs SET state='installed' WHERE id=?", (key,))
                            status = "installed"
                db.commit()
                output.append({"id": key, "status": status})
            except (OSError, KeyError, TypeError, ValueError, IndexError) as exc:
                db.rollback()
                output.append({"file": path.name if path else rollback, "error": str(exc)})
        if not rollback:
            output.extend(reconcile_reviews(root, target.parent, db))
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rollback", metavar="ID")
    args = parser.parse_args()
    home = Path.home()
    result = reconcile(home / ".rsie" / "instruction-fixes", home / ".codex" / "AGENTS.md", args.rollback)
    print(json.dumps(result))
    raise SystemExit(any("error" in row or row.get("status") == "instruction-missing" for row in result))
