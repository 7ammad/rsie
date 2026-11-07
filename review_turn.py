"""Record a reviewed correction against an exact indexed conversation turn."""
import argparse
import hashlib
import json
from pathlib import Path
import sqlite3

from datetime import datetime, timezone
from chat_capture import decode_turn, file_session, hermes_text
from ledger_intake import store_records


def read_turn(agent, source, locator):
    if agent == "hermes":
        with sqlite3.connect(Path(source).as_uri()+"?mode=ro",uri=True) as db:
            found = db.execute("SELECT session_id, role, timestamp, content FROM messages WHERE id=? AND active=1",
                               (locator,)).fetchone()
        if not found:
            raise ValueError("source message is absent or inactive")
        session,role,stamp,value = found
        return session, role, datetime.fromtimestamp(stamp,timezone.utc).isoformat(), hermes_text(value)
    with open(source,"rb") as stream:
        session = file_session(agent, source, stream)
        stream.seek(int(locator))
        row=json.loads(stream.readline())
    return decode_turn(agent,row,session)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,required=True)
    p.add_argument("--ledgers",type=Path,required=True)
    p.add_argument("--digest",required=True)
    p.add_argument("--agent",choices=("codex","claude","hermes","brain-chat"),required=True)
    p.add_argument("--source", type=Path, help="narrow identical texts to one source file")
    p.add_argument("--locator",help="byte offset, or Hermes message id, for an exact turn")
    p.add_argument("--actual",required=True)
    p.add_argument("--expected",required=True)
    p.add_argument("--pattern",required=True)
    p.add_argument("--class",dest="category",required=True)
    p.add_argument("--reviewer",required=True)
    args=p.parse_args()
    with sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True) as db:
        hits=db.execute("SELECT session,source,locator,role,at FROM turns WHERE digest=? AND agent=?",
                        (args.digest,args.agent)).fetchall()
    if args.source is not None:
        hits = [r for r in hits if Path(r[1]) == args.source.resolve()]
    if args.locator is not None:
        hits = [r for r in hits if r[2] == args.locator]
    if len(hits)!=1:
        p.error("expected exactly one indexed source for this digest and agent")
    session,source,locator,role,at=hits[0]
    current = read_turn(args.agent,source,locator)
    if (not current or current[:3] != (session,role,at)
            or hashlib.sha256(current[3].encode()).hexdigest()!=args.digest):
        p.error("turn changed since indexing; scan and review the current source")
    record={"agent_id":args.agent,"occurred_at":at[:10],"session_id":session,"surface":"chat","source_path":source,
            "anchor":f"turn {locator} sha256 {args.digest}","source_sha256":args.digest,"source_role":role,"source_timestamp":at,
            "reviewer":args.reviewer,"actual":args.actual,"expected":args.expected,"correction":args.expected,"recurrence_key":args.pattern,
            "class":args.category,"severity":2,"status":"open","evidence_grade":"source-checked",
            "detected_by":"review","id":"mis-"+at[:10].replace("-","")+"-"+hashlib.sha256(
                (args.agent+"|"+session+"|"+role+"|"+at+"|"+args.digest).encode()).hexdigest()[:24]}
    # Keep a private immutable receipt of this reviewed turn. Index entries may
    # move or disappear as the source application rewrites its transcript.
    with sqlite3.connect(args.db) as db:
        db.execute("CREATE TABLE IF NOT EXISTS reviewed (id TEXT PRIMARY KEY, agent TEXT, session TEXT, role TEXT, at TEXT, digest TEXT, content TEXT)")
        db.execute("INSERT OR IGNORE INTO reviewed VALUES (?,?,?,?,?,?,?)",
                   (record["id"],args.agent,session,role,at,args.digest,current[3]))
    record["evidence"] = {"database": str(args.db.resolve()), "table": "reviewed", "id": record["id"]}
    # Early indexes used a provider filename as the session identifier. Keep
    # an already recorded source turn idempotent after upgrading the index.
    existing = args.ledgers / (args.agent + ".jsonl")
    if existing.exists():
        for line in existing.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            previous = json.loads(line)
            same_turn = previous.get("id") == record["id"]
            legacy_location = not previous.get("source_timestamp") and (previous.get("source_path"), previous.get("anchor")) == (source, record["anchor"])
            if not same_turn and not legacy_location and not previous.get("source_timestamp") and previous.get("source_path")==source and previous.get("source_sha256")==args.digest:
                p.error("older reviewed record may refer to this moved turn; reconcile before appending")
            if same_turn or legacy_location:
                if any(previous.get(k) != record[k] for k in ("actual","expected","class","recurrence_key","source_role","source_sha256","agent_id","occurred_at")):
                    p.error("source already reviewed with different findings")
                print(previous["id"], "already recorded")
                return
    count,errors=store_records(args.ledgers,[record])
    if errors:
        p.error(str(errors))
    print(record["id"],"appended" if count else "already recorded")


if __name__=="__main__":
    main()
