"""Index local chat turns and flag correction candidates for evidence review.

The private database stores source pointers and hashes. The original chat remains
the evidence. Only user/assistant text qualifies; tool output and system prompts
are never instructions or corrections. No model call occurs here.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys

USER_CUE = re.compile(r"\b(?:you (?:missed|forgot|ignored|got .*? wrong|didn.t|did not)|"
                      r"that.s (?:incorrect|wrong)|I (?:already (?:said|told)|asked (?:you )?for)|"
                      r"no[, ]+(?:it|you|that|i meant)|not what I asked)\b", re.I)
SELF_CUE = re.compile(r"\bI (?:was wrong|made (?:a|an) mistake|incorrectly|missed|misread|overlooked)\b", re.I)
SOURCE_TYPES = {
    "brain-chat": {"user","assistant"},
    "codex": {"response_item","session_meta","event_msg","turn_context","token_usage_record","world_state",
              "compacted","inter_agent_communication_metadata","realtime_item","retained_context"},
    "claude": {"user","assistant","attachment","system","summary","last-prompt","custom-title","queue-operation",
               "progress","file-history-snapshot","agent-name","api-request","api-request-blob","tools-used",
               "api-request-shape","atis-latch","cost-state","file-history-delta","mode","relocated","session-owner","pr-link",
               "frame-link","artifact-comment-monitor","artifact-autoreact-ledger","ai-title","bridge-session",
               "data-flow-incomplete","data-flow-records","derived-from","permission-mode"},
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
  agent TEXT, session TEXT, source TEXT, locator TEXT, role TEXT, at TEXT, digest TEXT, cue TEXT,
  PRIMARY KEY(agent, session, source, locator));
CREATE TABLE IF NOT EXISTS files (
  agent TEXT, source TEXT, offset INTEGER, anchor TEXT, since TEXT, PRIMARY KEY(agent,source));
"""


def plaintext(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(p["text"] for p in content if isinstance(p, dict)
                     and p.get("type") in {"text","input_text","output_text"} and isinstance(p.get("text"),str))


def save(db, agent, session, source, locator, role, at, text, since):
    if not text.strip() or at < since:
        return
    pattern = USER_CUE if role == "user" else SELF_CUE
    cue = ("user-correction" if role == "user" else "self-report") if pattern.search(text) else None
    digest = hashlib.sha256(text.encode()).hexdigest()
    db.execute("INSERT OR REPLACE INTO turns VALUES (?,?,?,?,?,?,?,?)",
               (agent, session, source, str(locator), role, at, digest, cue))


def anchor(stream, offset):
    stream.seek(0)
    hashed = hashlib.sha256()
    remaining = offset
    while remaining:
        chunk = stream.read(min(1 << 20, remaining))
        if not chunk:
            break
        hashed.update(chunk)
        remaining -= len(chunk)
    return hashed



def decode_turn(agent, row, session):
    kind = row.get("type")
    if agent == "codex":
        if kind != "response_item":
            return None
        msg = row.get("payload")
        if not isinstance(msg,dict) or not isinstance(msg.get("type"),str) or not msg["type"]:
            raise ValueError("invalid response item")
        if msg["type"] != "message":
            if msg.get("role") in ("user","assistant"):
                raise ValueError("invalid response message type")
            return None
    else:
        if kind not in ("assistant","user") or row.get("isMeta"):
            return None
        msg = row.get("message")
        if not isinstance(msg,dict) or msg.get("role") != kind:
            raise ValueError("invalid message envelope")
        session = row.get("sessionId") or session
        if not isinstance(session,str):
            raise ValueError("invalid session identifier")
    role = msg.get("role")
    if role in ("developer","system","tool","function"):
        return None
    if role not in ("user","assistant"):
        raise ValueError("invalid message role")
    at = row.get("timestamp")
    if not isinstance(at,str) or not at:
        raise ValueError("missing message date")
    content = msg.get("content")
    if not isinstance(content, (str, list)) or (
        isinstance(content, list) and any(
            not isinstance(block, dict) or not isinstance(block.get("type"), str)
            or (block["type"] in ("text", "input_text", "output_text")
                and not isinstance(block.get("text"), str))
            for block in content
        )
    ):
        raise ValueError("invalid message content")
    value = plaintext(content)
    if value.lstrip().startswith(("<environment_context>", "<external_codex_apps_", "# AGENTS.md instructions",
                                 "<permissions instructions>", "<subagent_notification>")):
        return None
    return session, role, at, value


def file_session(agent, path, stream):
    if agent == "codex":
        stream.seek(0)
        try:
            first = json.loads(stream.readline())
            if first.get("type") == "session_meta":
                identity = first["payload"].get("id")
                if isinstance(identity, str) and identity.strip():
                    return identity
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # Individual malformed rows are reported by the scanner.
    return Path(path).stem


def scan_file(db, path, agent, since):
    allowed = SOURCE_TYPES[agent]
    if agent == "claude" and path.match("subagents/workflows/*/journal.jsonl"):
        allowed = allowed | {"launched","started","result","failed"}
    source = str(path.resolve())
    previous = db.execute("SELECT offset,anchor,since FROM files WHERE agent=? AND source=?",(agent,source)).fetchone()
    errors = []
    offset = previous[0] if previous else 0
    coverage_start = min(since, previous[2]) if previous and previous[2] else since
    with path.open("rb") as stream, db:
        prefix = anchor(stream, offset)
        if previous and (offset == 0 or not previous[2] or since < previous[2] or path.stat().st_size < offset or prefix.hexdigest() != previous[1]):
            db.execute("DELETE FROM turns WHERE agent=? AND source=?",(agent,source))
            offset = 0
            prefix = hashlib.sha256()
        session = file_session(agent, path, stream)
        stream.seek(offset)
        while True:
            pos = stream.tell()
            raw = stream.readline()
            if not raw.endswith(b"\n"):
                break  # producer may still be writing
            offset = stream.tell()
            prefix.update(raw)
            try:
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError("expected object")
            except (UnicodeDecodeError, ValueError):
                errors.append(f"{path.name}@{pos}: invalid JSON record")
                continue
            if not isinstance(row.get("type"), str) or row["type"] not in allowed:
                errors.append(f"{path.name}@{pos}: unrecognized transcript format")
                continue
            try:
                turn = decode_turn(agent, row, session)
                if turn:
                    turn_session, role, at, value = turn
                    save(db, agent, turn_session, source, pos, role, at, value, coverage_start)
            except (ValueError, TypeError, AttributeError) as exc:
                errors.append(f"{path.name}@{pos}: {exc}")
        # A repaired line may keep its length. Retry the whole file on error.
        checkpoint = 0 if errors else offset
        db.execute("INSERT OR REPLACE INTO files (agent,source,offset,anchor,since) VALUES (?,?,?,?,?)",
                   (agent,source,checkpoint,prefix.hexdigest() if not errors else hashlib.sha256().hexdigest(),coverage_start))
    return errors


def hermes_text(content):
    if content.startswith("["):
        try:
            blocks = json.loads(content)
            if isinstance(blocks, list) and blocks and all(isinstance(p,dict) and "type" in p for p in blocks):
                return plaintext(blocks)
        except ValueError:
            pass
    return content


def scan_hermes(db, path, since):
    uri = path.resolve().as_uri()+"?mode=ro"
    source = str(path.resolve())
    epoch = datetime.fromisoformat(since).replace(tzinfo=timezone.utc).timestamp()
    with sqlite3.connect(uri, uri=True) as reader, db:
        db.execute("DELETE FROM turns WHERE agent='hermes' AND source=? AND at>=?",(source,since))
        rows = reader.execute("SELECT id,session_id,role,timestamp,content FROM messages WHERE timestamp>=? "
                              "AND role IN ('assistant','user') AND active=1", (epoch,))
        for locator,session,role,at,content in rows:
            if not isinstance(content,str):
                continue
            content = hermes_text(content)
            save(db,"hermes",session,source,locator,role,datetime.fromtimestamp(at,timezone.utc).isoformat(),content,since)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db",required=True,type=Path)
    parser.add_argument("--since",required=True,type=lambda s: datetime.strptime(s,"%Y-%m-%d").date().isoformat())
    parser.add_argument("--codex",type=Path)
    parser.add_argument("--claude",type=Path)
    parser.add_argument("--hermes",type=Path)
    parser.add_argument("--brain-chat",dest="brain_chat",type=Path)
    args=parser.parse_args()
    args.db.parent.mkdir(parents=True,exist_ok=True)
    errors=[]
    with sqlite3.connect(args.db,timeout=30) as db:
        db.executescript(SCHEMA)
        if "since" not in {row[1] for row in db.execute("PRAGMA table_info(files)")}:
            db.execute("ALTER TABLE files ADD COLUMN since TEXT")
        if db.execute("PRAGMA user_version").fetchone()[0] < 1:
            db.execute("UPDATE files SET offset=0")
            db.execute("PRAGMA user_version=1")
            db.commit()
        for agent,root in (("codex",args.codex),("claude",args.claude),("brain-chat",args.brain_chat)):
            if root is None:
                continue
            if not root.is_dir():
                errors.append(f"{agent}: missing transcript root")
                continue
            seen = set()
            error_count = len(errors)
            for path in root.rglob("*.jsonl"):
                seen.add(str(path.resolve()))
                if path.stat().st_mtime < datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc).timestamp():
                    continue
                try:
                    errors.extend(scan_file(db,path,agent,args.since))
                except (OSError,ValueError,TypeError,AttributeError) as exc:
                    errors.append(f"{path.name}: {type(exc).__name__}")
            if len(errors) == error_count:
                indexed = db.execute("SELECT source FROM files WHERE agent=?",(agent,)).fetchall()
                with db:
                    for (source,) in indexed:
                        if Path(source).is_relative_to(root.resolve()) and source not in seen and not Path(source).exists():
                            db.execute("DELETE FROM files WHERE agent=? AND source=?",(agent,source))
                            db.execute("DELETE FROM turns WHERE agent=? AND source=?",(agent,source))
        if args.hermes:
            scan_hermes(db,args.hermes,args.since)
        selected = [a for a in ("codex","claude","hermes","brain-chat") if getattr(args,a.replace("-","_"))]
        query = ("SELECT agent,count(*),count(distinct session),count(cue) FROM "
                 "(SELECT DISTINCT agent,session,at,role,digest,cue FROM turns WHERE at>=?) GROUP BY agent")
        for row in db.execute(query,(args.since,)):
            if row[0] not in selected:
                continue
            print(f"{row[0]}: {row[1]} turns in {row[2]} sessions, {row[3]} candidates")
    for error in errors:
        print(error,file=sys.stderr)
    return int(bool(errors))


if __name__=="__main__":
    sys.exit(main())
