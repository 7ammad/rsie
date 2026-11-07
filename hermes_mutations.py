"""Copy Hermes skill-mutation receipts into the private capture index for later evaluation."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import sqlite3


def import_mutations(source, index):
    counts = {"observed": 0, "inserted": 0, "unchanged": 0, "pending": 0}
    errors = []
    with source.open("rb") as stream, closing(sqlite3.connect(index, timeout=10)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS hermes_mutations (
            source TEXT, id TEXT, at TEXT, actor TEXT, action TEXT, skill TEXT, session TEXT,
            offset INTEGER, sha256 TEXT, receipt TEXT, PRIMARY KEY(source,id))""")
        origin = str(source.resolve())
        while True:
            offset = stream.tell()
            line = stream.readline()
            if not line:
                break
            if not line.strip():
                continue
            counts["observed"] += 1
            try:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    if not line.endswith(b"\n"):
                        counts["pending"] += 1
                        break
                    raise
                for key in ("id", "ts", "actor", "action", "skill"):
                    if not isinstance(row[key], str) or not row[key].strip():
                        raise ValueError("missing " + key)
                timestamp = row["ts"]
                datetime.fromisoformat(timestamp[:-1] + "+00:00" if timestamp.endswith("Z") else timestamp)
                if not all(isinstance(row[k], list) for k in ("before", "after")):
                    raise ValueError("invalid file receipts")
                evidence = row["evidence"]
                if not isinstance(evidence, dict):
                    raise ValueError("invalid evidence")
                session = evidence.get("session_id")
                if session is not None and not isinstance(session, str):
                    raise ValueError("invalid session id")
                receipt = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                digest = hashlib.sha256(receipt.encode()).hexdigest()
                saved = db.execute("SELECT sha256 FROM hermes_mutations WHERE source=? AND id=?",
                                   (origin, row["id"])).fetchone()
                if saved:
                    if saved[0] != digest:
                        raise ValueError("existing mutation ID has different contents")
                    db.execute("UPDATE hermes_mutations SET offset=? WHERE source=? AND id=? AND offset<>?",
                               (offset, origin, row["id"], offset))
                    counts["unchanged"] += 1
                else:
                    db.execute("INSERT INTO hermes_mutations VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (origin, row["id"], row["ts"], row["actor"], row["action"], row["skill"],
                                session, offset, digest, receipt))
                    counts["inserted"] += 1
            except (KeyError, TypeError, ValueError) as exc:
                errors.append(f"Hermes skill mutation at byte {offset}: {exc}")
    return counts, errors
