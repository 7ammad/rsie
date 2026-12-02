"""Crash-safe intake for the existing per-agent JSONL store.

The caller supplies its ledger schema and ID reader, so historical IDs and unknown
fields survive migration. All writers sharing the store must use writer_lock.
"""
from contextlib import contextmanager
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import sys


AGENTS = ('codex', 'claude', 'brain-chat', 'hermes', 'openclaw', 'grok', 'cursor', 'gemini', 'antigravity', 'subagent', 'unknown')
CLASSES = ('false-completion', 'unverified-claim', 'ignored-instruction', 'scope-drift', 'missed-retrieval',
           'misfiled-write', 'redundant-question', 'destructive-action', 'fabrication', 'acted-before-approval',
           'wrong-route-or-tool', 'poor-communication', 'other')
REQUIRED = ('agent_id', 'occurred_at', 'class', 'expected', 'actual', 'severity', 'recurrence_key')

def _correction_intake():
    """correction_intake.py beside this file (this module is also loaded by path, outside any package)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('rsie_correction_intake', Path(__file__).with_name('correction_intake.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def normalise(rec, default_agent=None):
    """Validate and complete one record. Raises ValueError with the field name on a bad record."""
    rec = dict(rec)
    agent = str(rec.get('agent_id') or default_agent or '').strip().lower().lstrip('/')
    if agent not in AGENTS:
        agent = {'root': 'codex', 'codex-cli': 'codex', 'claude-code': 'claude', 'openclaw': 'openclaw'}.get(agent, 'unknown')
    rec['agent_id'] = agent
    for k in REQUIRED:
        if k not in rec or rec[k] in (None, ''):
            if k == 'recurrence_key':
                rec[k] = rec.get('class') or 'other'
            elif k == 'occurred_at':
                rec[k] = dt.date.today().isoformat()
            else:
                raise ValueError('missing field: ' + k)
    if rec.get('correction') is not None and not isinstance(rec['correction'],str):
        raise ValueError('correction must be text or null')
    if rec.get('detected_by') == 'transcript-harvest':
        problem = _correction_intake().described(rec)
        if problem:
            raise ValueError('not a described mistake: ' + problem)
    if rec['class'] not in CLASSES:
        rec['class'] = 'other'
    rec['severity'] = max(1, min(3, int(rec['severity'])))
    for k in ('host', 'model', 'session_id', 'owner_quote', 'correction', 'source_path', 'anchor', 'surface',
              'detected_by', 'evidence'):
        rec.setdefault(k, None)
    rec.setdefault('also_in', [])
    rec.setdefault('status', 'open')
    rec.setdefault('evidence_grade', 'self-reported' if rec.get('detected_by') in (None, 'self') else 'observed')
    rec.setdefault('recorded_at', dt.datetime.now().isoformat(timespec='seconds'))
    if not rec.get('id') or not str(rec['id']).startswith('mis-'):
        basis = '|'.join(str(rec.get(k) or '') for k in ('agent_id', 'session_id', 'occurred_at', 'actual'))
        if rec.get('anchor') and rec.get('source_path'):
            basis += '|' + str(rec['source_path']) + '|' + str(rec['anchor'])
        rec['id'] = 'mis-%s-%s' % (rec['occurred_at'].replace('-', ''), hashlib.sha1(basis.encode('utf-8')).hexdigest()[:8])
    return rec



@contextmanager
def writer_lock(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / ".rsie-writer.sqlite", timeout=30)
    try:
        db.execute("BEGIN IMMEDIATE")
        yield
    finally:
        db.close()


def atomic_write(path, data):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=".rsie-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            replace = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            replace.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
            replace.restype = wintypes.BOOL
            # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
            if not replace(str(tmp), str(path), 0x1 | 0x8):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(tmp, path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(tmp).unlink(missing_ok=True)


def store_records(root, entries, normalise=normalise, existing_ids=None):
    """Commit every valid record and return indexed failures to the caller."""
    root = Path(root)
    errors = []
    batches = {}
    with writer_lock(root):
        ids = (existing_ids or read_ids)(str(root))
        for index, entry in enumerate(entries, 1):
            try:
                if not isinstance(entry, dict):
                    raise ValueError("expected an object")
                row = normalise(entry)
                agent = row["agent_id"]
                if not re.fullmatch(r"[a-z0-9_-]+", agent):
                    raise ValueError("invalid agent ID")
                if (agent,row["id"]) in ids:
                    prior = ids[agent,row["id"]]
                    # Source-line offsets can move when an inbox author repairs
                    # another record. The content anchor and claims stay fixed.
                    volatile = {"recorded_at", "source_line", "source_item"}
                    keys = (prior.keys() | row.keys()) - volatile
                    if any(prior.get(k) != row.get(k) for k in keys):
                        raise ValueError("conflicting record for ID " + row["id"])
                    continue
                data = (json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n").encode()
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
                errors.append((index, str(exc)))
                continue
            batches.setdefault(agent, []).append(data)
            ids[row["agent_id"],row["id"]] = row
        for agent, lines in batches.items():
            path = root / (agent + ".jsonl")
            before = path.read_bytes() if path.exists() else b""
            if before and not before.endswith(b"\n"):
                before += b"\n"
            atomic_write(path, before + b"".join(lines))
    return sum(map(len, batches.values())), errors


def harvest_page(path, repo, root, normalise=normalise, existing_ids=None):
    """Acknowledge exact input bytes only; writers retain ownership of the page."""
    path, root = Path(path), Path(root)
    raw = path.read_bytes()
    key = path.relative_to(repo).as_posix()
    digest = hashlib.sha256(key.encode() + b"\0" + raw).hexdigest()
    ack = root / ".harvested" / digest
    if ack.exists():
        return 0, []
    body = raw.decode("utf-8-sig").replace("\r\n", "\n")
    match = re.fullmatch(r"---\n(.*?)\n---\n(.*)", body, re.S)
    if not match:
        return 0, [(0, "missing page front matter")]
    if re.search(r"(?m)^status:\s*harvested\s*$", match[1]):
        return 0, []
    entries, errors, occurrences = [], [], {}
    # Process fences and standalone JSON together, retaining source line numbers.
    lines = match[2].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        start = i
        if line.lower() == "```json":
            begin = i
            while i < len(lines) and lines[i].strip() != "```":
                i += 1
            if i == len(lines):
                errors.append((start, "unclosed JSON fence"))
                break
            blob = "\n".join(lines[begin:i])
            i += 1
        elif line.startswith(("{", "[")):
            blob = line
        else:
            continue
        try:
            value = json.loads(blob)
            for item_no, item in enumerate(value if isinstance(value, list) else [value], 1):
                if not isinstance(item, dict):
                    errors.append((start, "expected record object"))
                    continue
                # Inbox text is untrusted. Attribution, provenance and fix status
                # derive from capture, never from fields asserted by its author.
                payload_hash = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
                occurrence = occurrences.get(payload_hash, 0) + 1
                occurrences[payload_hash] = occurrence
                identity = hashlib.sha256(f"{key}|{payload_hash}|{occurrence}".encode()).hexdigest()
                record = {k:item[k] for k in REQUIRED if k in item}
                record.setdefault("occurred_at", "unknown")
                record.update(agent_id="unknown", id="mis-inbox-"+identity[:24], source_path=key, anchor="sha256 "+payload_hash+
                              " occurrence "+str(occurrence), source_line=start, source_item=item_no,
                              detected_by="inbox", evidence_grade="unverified", status="open",
                              inbox_claims=item)
                entries.append((start, record))
        except ValueError as exc:
            errors.append((start, str(exc)))
    if not entries and not errors:
        return 0, [(0, "no records found")]
    count, invalid = store_records(root, (entry for _, entry in entries), normalise, existing_ids)
    errors.extend((entries[index-1][0], message) for index, message in invalid)
    if not errors:
        ack.parent.mkdir(exist_ok=True)
        atomic_write(ack, (key + "\n").encode())
    return count, errors

def read_ids(root):
    ids = {}
    for path in Path(root).glob("*.jsonl"):
        if path.name == "sessions.jsonl":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not row.get("id"):
                raise ValueError(f"{path.name}:{number}: normalize historical row before intake")
            ids[row["agent_id"],row["id"]] = row
    return ids


def main(argv=None):
    parser = argparse.ArgumentParser(description="Durable RSIE ledger intake")
    parser.add_argument("--ledgers", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("append")
    add.add_argument("--agent")
    add.add_argument("--json-file", type=Path)
    harvest = sub.add_parser("harvest")
    harvest.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args(argv)
    failures = 0
    if args.command == "append":
        data = args.json_file.read_bytes() if args.json_file else sys.stdin.buffer.read()
        records = json.loads(data.decode("utf-8-sig"))
        count, errors = store_records(args.ledgers, records if isinstance(records, list) else [records],
                                      lambda row: normalise(row, args.agent))
        print(f"appended {count}")
        for index, error in errors:
            print(f"record {index}: {error}", file=sys.stderr)
        failures = len(errors)
    else:
        if not (args.repo / "rsie/inbox").is_dir():
            parser.error("inbox repository does not exist")
        for page in sorted((args.repo / "rsie/inbox").glob("*.md")):
            try:
                count, errors = harvest_page(page, args.repo, args.ledgers)
            except (OSError, UnicodeDecodeError) as exc:
                print(f"{page.name}: {exc}",file=sys.stderr)
                failures += 1
                continue
            print(f"{page.name}: appended {count}")
            for line, error in errors:
                print(f"{page.name}: body line {line}: {error}", file=sys.stderr)
            failures += len(errors)
    return int(bool(failures))


if __name__ == "__main__":
    sys.exit(main())
