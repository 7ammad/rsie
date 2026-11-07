"""Queue native session signals and run the local transcript sweep."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from hermes_mutations import import_mutations
from ledger_intake import atomic_write, writer_lock

EVENTS = {"SessionStart", "SessionEnd", "Stop", "UserPromptSubmit"}


def queue(home, agent, event):
    name = event.get("hook_event_name")
    session = event.get("session_id")
    if name not in EVENTS or not isinstance(session, str) or not session:
        raise ValueError("unsupported hook payload")
    home.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(home / "queue.sqlite", timeout=1) as db:
        db.execute("CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, session TEXT, event TEXT)")
        db.execute("INSERT INTO pending (agent,session,event) VALUES (?,?,?)",(agent,session,name))
    # Hooks deliberately print no response and cannot request a continuation.


def sweep(home, config_path):
    home.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or not isinstance(config.get("sources"),dict):
        raise ValueError("sources must be a mapping of host to transcript location")
    script = Path(__file__).with_name("chat_capture.py")
    with sqlite3.connect(home / "queue.sqlite", timeout=5) as db:
        db.execute("CREATE TABLE IF NOT EXISTS pending (id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, session TEXT, event TEXT)")
        selected = tuple(config["sources"])
        if not selected:
            raise ValueError("no capture sources configured")
        placeholders = ",".join("?" for _ in selected)
        match = "agent IN (" + placeholders + ")"
        high, queued = db.execute("SELECT coalesce(max(id),0),count(*) FROM pending WHERE "+match,selected).fetchone()
    args = [sys.executable,"-B",str(script),"--db",str(home/"capture.sqlite"),"--since",config["since"]]
    for source, root in config["sources"].items():
        if source not in {"claude","codex","hermes","brain-chat"}:
            raise ValueError("unsupported source: "+source)
        if not isinstance(root, str) or not root.strip():
            raise ValueError("missing transcript root for "+source)
        args.extend(["--"+source,root])
    result = subprocess.run(args,capture_output=True,text=True,encoding="utf-8",errors="replace")
    status = {"started":now.isoformat(),"finished":datetime.now(timezone.utc).isoformat(),
              "queued":queued,"exit":result.returncode,"summary":result.stdout.splitlines(),"errors":result.stderr.splitlines()}
    if "hermes_mutations" in config:
        try:
            counts, errors = import_mutations(Path(config["hermes_mutations"]), home / "capture.sqlite")
            status["hermes_mutations"] = counts
        except (OSError, TypeError, sqlite3.Error) as exc:
            errors = [f"Hermes mutation intake: {exc}"]
        status["errors"].extend(errors)
        if errors:
            status["exit"] = 1
    status["finished"] = datetime.now(timezone.utc).isoformat()
    atomic_write(home / "last-attempt.json", json.dumps(status,indent=2).encode())
    if status["exit"] == 0:
        with sqlite3.connect(home / "queue.sqlite", timeout=5) as db:
            db.execute("DELETE FROM pending WHERE id<=? AND "+match,(high,*selected))
        atomic_write(home / "last-success.json", json.dumps(status,indent=2).encode())
    print(json.dumps(status))
    return status["exit"]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home",type=Path,default=Path.home()/".rsie")
    sub=parser.add_subparsers(dest="op",required=True)
    event=sub.add_parser("event")
    event.add_argument("--agent",choices=["codex","claude","hermes"],required=True)
    run=sub.add_parser("sweep")
    run.add_argument("--config",type=Path,required=True)
    args=parser.parse_args()
    if args.op=="event":
        queue(args.home,args.agent,json.load(sys.stdin.buffer))
        return 0
    with writer_lock(args.home / "worker"):
        try:
            return sweep(args.home,args.config)
        except (ValueError, OSError, TypeError, KeyError, sqlite3.Error) as exc:
            failure = {"finished":datetime.now(timezone.utc).isoformat(), "exit":1,
                       "errors":[f"{type(exc).__name__}: {exc}"]}
            atomic_write(args.home/"last-attempt.json", json.dumps(failure,indent=2).encode())
            print(json.dumps(failure),file=sys.stderr)
            return 1


if __name__=="__main__":
    sys.exit(main())
