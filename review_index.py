"""Select fresh Codex exchanges for candidate review, with a local daily call limit."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import sqlite3

from behavior_review import configured_binary, review
from chat_capture import anchor
from ledger_intake import atomic_write, writer_lock
from review_turn import read_turn

SECRET = re.compile(
    r"(?i)\b(?:set-)?cookie[\x22\x27]?\s*:\s*\S+"
    r"|(?:^|\s)(?:--cookie(?:=|\s+)|-b\s*)[\x22\x27]?[^\s=]+=[^\s]+"
    r"|[?&](?:token|code|sig|signature|oauth_request|x-amz-credential|x-amz-signature|access_token|api_key)=[^&#\s]+|\bBearer\s+[A-Za-z0-9._~+/=-]+|(?:^|\s)(?:-u\s*\S+|(?:--user|--proxy-user|--oauth2-bearer)(?:=|\s+)\S+)|\b[a-z][a-z0-9+.\-]*://[^/\s@]*:[^/\s@]+@|-----BEGIN .*PRIVATE KEY|(?:api[_ -]?key|access[_ -]?token|authorization|password|client[_ -]?secret|refresh[_ -]?token|secret[_ -]?(?:access[_ -]?)?key|private[_ -]?key|session[_ -]?token|credentials?)[\x22\x27]?\s*[:=]|\b(?:sk-|gh[pousr]_|github_pat_|AKIA|ASIA|xox[baprs]-)[A-Za-z0-9_-]{10,}")


def excerpt(row, *, complete=False):
    agent, session, source, locator, role, at, digest, _ = row
    turn = read_turn(agent, source, locator)
    if not turn or turn[:3] != (session, role, at):
        return None
    value = turn[3]
    if hashlib.sha256(value.encode()).hexdigest() != digest or SECRET.search(value):
        return None
    if complete:
        return value if len(value.encode()) <= 24000 else None
    return shorten(value)


def shorten(value):
    if len(value) > 1200:
        return value[:600] + "\n[excerpt shortened]\n" + value[-600:]
    return value


def final_response(row):
    try:
        with open(row[2], 'rb') as source:
            source.seek(int(row[3]))
            return json.loads(source.readline()).get("payload", {}).get("phase") == "final_answer"
    except (OSError, ValueError, AttributeError):
        return None


def cached_phases(cache, files):
    """Reuse indexed phases across appends, invalidating a source if its old prefix changed."""
    cache.execute("CREATE TABLE IF NOT EXISTS phase_cache (source TEXT, locator TEXT, token TEXT, final INTEGER NOT NULL, PRIMARY KEY(source,locator))")
    cache.execute("CREATE TABLE IF NOT EXISTS phase_sources (source TEXT PRIMARY KEY, offset INTEGER, anchor TEXT)")
    cache.execute("DROP TABLE IF EXISTS phases")
    # Older phase caches had no source checkpoint to prove the envelope was unchanged.
    cache.execute("DELETE FROM phase_cache WHERE source NOT IN (SELECT source FROM phase_sources)")
    previous = {source: (offset, digest) for source, offset, digest in cache.execute("SELECT * FROM phase_sources")}
    for source in previous.keys() - files.keys():
        cache.execute("DELETE FROM phase_cache WHERE source=?", (source,))
        cache.execute("DELETE FROM phase_sources WHERE source=?", (source,))
    for source, checkpoint in files.items():
        old = previous.get(source)
        if old == checkpoint and checkpoint[0] > 0:
            continue
        append_only = False
        if old and 0 < old[0] < checkpoint[0]:
            try:
                with open(source, "rb") as stream:
                    append_only = anchor(stream, old[0]).hexdigest() == old[1]
            except OSError:
                pass
        if not append_only:
            cache.execute("DELETE FROM phase_cache WHERE source=?", (source,))
        cache.execute("INSERT OR REPLACE INTO phase_sources VALUES (?,?,?)", (source, *checkpoint))
    return {(s, loc): (token, final) for s, loc, token, final in cache.execute("SELECT * FROM phase_cache")}


def feedback_key(owner, prior):
    """Bind an owner reply to its exact predecessor across identical transcript copies."""
    identity = [owner[1], owner[5:7], prior[4:7] if prior else None]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


# Search only direct owner acknowledgments at the start of the next turn.
# A match gets one review slot; the reviewer still decides whether a method worked.
OWNER_OUTCOME = re.compile(
    r"^(?:(?:ok(?:ay)?|yes|thanks)[ ,.!]+)?(?:"
    r"(?:it|that|this) (?:worked|fixed (?:it|the (?:issue|problem)))\b"
    r"|approved[ .!,]+(?:please )?(?:save|keep|use|adopt)\b)", re.I)


def contextual_evidence(history, prior_count, previous, evidence):
    prior, context = [], []
    size = 0
    for pos in range(prior_count):
        user = history[pos]
        value = excerpt(user, complete=True)
        if value is None:
            return None
        size += len(value.encode()) + 7
        if size > 24000:
            return None
        prior.append(user)
        context.append("user: " + value)
    if previous:
        answer = excerpt(previous)
        if not answer:
            return None
        prior.append(previous)
        context.append("assistant: " + answer)
        evidence = ("Earlier user requests and most recent answer (earlier answers omitted; use uncertain when needed):\n"
                    + "\n".join(context) + "\nFollowing user message: " + evidence)
    return evidence, prior


def confirmed_outcome(opportunities, seen, cache):
    """Find one ordinary final answer with attributable, outcome-bearing owner feedback."""
    if cache is not None:
        cache.execute("CREATE TABLE IF NOT EXISTS outcome_nonmatches_v1 (digest TEXT PRIMARY KEY)")
    for _, _, key, users, answer, feedback, history, prior_count, previous in sorted(
            opportunities, key=lambda op: op[1], reverse=True):
        if not feedback or len(users) != 1:
            continue
        try:
            if cache is not None and cache.execute(
                    "SELECT 1 FROM outcome_nonmatches_v1 WHERE digest=?", (feedback[6],)).fetchone():
                continue
            owner = excerpt(feedback, complete=True)
            if not owner:
                continue
            if not OWNER_OUTCOME.match(owner.strip()):
                if cache is not None:
                    cache.execute("INSERT OR IGNORE INTO outcome_nonmatches_v1 VALUES (?)", (feedback[6],))
                continue
            with open(answer[2], "rb") as source:
                meta = json.loads(source.readline())["payload"]
            if (meta.get("id") != answer[1] or meta.get("source") not in ("vscode", "cli", "appServer", "desktop")
                    or any(re.fullmatch(r"\.?rsie(?:[-_].*)?", part, re.I)
                           for part in PureWindowsPath(meta.get("cwd", "")).parts)):
                continue
            request = excerpt(users[0], complete=True)
            response = excerpt(answer, complete=True)
            if (not request or len(request) > 2200 or not response or not final_response(answer)
                    or request.lstrip().startswith(("<", "#", "Side conversation boundary.", "Workspace instructions:"))
                    or re.search(r"\bRSIE\b", "\n".join((request, response, owner)), re.I)):
                continue
            local = ("Following owner message about this answer (earlier history omitted; "
                        "assess only what this exchange establishes):\n" + shorten(owner))
            turns = [*users, answer, feedback]
            case = dict(id=key, request=request, response=shorten(response), evidence=shorten(owner))
            full = contextual_evidence(history, prior_count, previous, case["evidence"])
            if full and previous:
                evidence, prior = full
                case["evidence"] = evidence
                if not re.search(r"\bRSIE\b", evidence, re.I) and packet_fits([case]):
                    return case, [*prior, *turns], key
            # Only nominate a local method on the immediately attributable exchange.
            case["evidence"] = local
            identity = [feedback_key(feedback, answer), users[0][5:7], local, request, case["response"]]
            if previous:
                case["id"] = "outcome-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            if case["id"] not in seen and packet_fits([case]):
                return case, turns, key
        except (OSError, KeyError, ValueError, AttributeError, TypeError):
            continue


def packet_fits(cases):
    return len(json.dumps(cases, ensure_ascii=False).encode()) <= 24000


def provenance_rows(rows):
    return [dict(agent=t[0], session=t[1], source=t[2], locator=t[3], role=t[4], at=t[5], digest=t[6])
            for t in rows]


def select_cases(index, seen, count, cache=None):
    with closing(sqlite3.connect(index.resolve().as_uri()+"?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        rows = db.execute("""SELECT agent,session,source,locator,role,at,digest,cue FROM turns
            WHERE agent='codex' ORDER BY session,source,cast(locator AS integer)""").fetchall()
        files = {s: (offset, digest) for s, offset, digest in db.execute(
            "SELECT source,offset,anchor FROM files WHERE agent='codex'")}
    phases = cached_phases(cache, files) if cache is not None else {}
    feedback_candidates = set()
    if cache is not None and cache.execute("SELECT 1 FROM sqlite_master WHERE name='feedback_cases'").fetchone():
        feedback_candidates = {row[0] for row in cache.execute("SELECT id FROM feedback_cases WHERE label='correction'")}
    opportunities = []
    requests = []
    last_answer = None
    stream = None
    final_phase = False
    prior_users = []
    history_hash = hashlib.sha256()
    previous_answer = None
    for row in rows + [None]:
        new_stream = (row[1], row[2]) if row else None
        if new_stream != stream or (row and row[4] == "user" and final_phase):
            if requests and last_answer and final_phase:
                feedback = row if new_stream == stream and row and row[4] == "user" else None
                identity = [stream, history_hash.hexdigest(), previous_answer[3:7] if previous_answer else None,
                            [u[3:7] for u in requests], last_answer[3:7], feedback[3:7] if feedback else None]
                key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
                if key not in seen:
                    flagged = feedback and (feedback[7] or feedback_key(feedback, last_answer) in feedback_candidates)
                    opportunities.append((bool(flagged), last_answer[5], key, requests, last_answer, feedback,
                                          prior_users, len(prior_users), previous_answer))
                for user in requests:
                    history_hash.update(json.dumps(user[3:7]).encode() + b"\n")
                prior_users.extend(requests)
                previous_answer = last_answer
            if new_stream != stream:
                prior_users = []
                history_hash = hashlib.sha256()
                previous_answer = None
            requests = []
            last_answer = None
            final_phase = False
        stream = new_stream
        if row and row[4] == "user":
            requests.append(row)
        elif row and requests:
            last_answer = row
            phase_key = hashlib.sha256(json.dumps(row[1:7]).encode()).hexdigest()
            location = (row[2], row[3])
            if phases.get(location, (None,))[0] != phase_key:
                phases[location] = (phase_key, final_response(row))
                if cache is not None and phases[location][1] is not None and row[2] in files:
                    cache.execute("INSERT OR REPLACE INTO phase_cache VALUES (?,?,?,?)", (*location, *phases[location]))
            final_phase = phases[location][1]
    cases = []
    provenance = {}
    reserved_key = None
    outcome = confirmed_outcome(opportunities, seen, cache)
    if outcome:
        case, rows, reserved_key = outcome
        cases.append(case)
        provenance[case["id"]] = provenance_rows(rows)
        if len(cases) == count:
            return cases, provenance
    for _, _, key, users, answer, feedback, history, prior_count, previous in sorted(opportunities, key=lambda op: op[:3], reverse=True):
        if key == reserved_key:
            continue
        try:
            parts = [excerpt(user, complete=True) for user in users]
            if not all(parts):
                continue
            request = "\n".join(parts)
            if len(request) > 2200:
                continue
            response = excerpt(answer)
            evidence = excerpt(feedback) if feedback else ""
            if evidence is None or not final_response(answer):
                continue
            enriched = contextual_evidence(history, prior_count, previous, evidence)
            if enriched is None:
                continue
            evidence, prior = enriched
        except (OSError, ValueError, AttributeError, TypeError, sqlite3.Error):
            continue
        if not request or not response or evidence is None:
            continue
        case = dict(id=key, request=request, response=response, evidence=evidence)
        if not packet_fits([*cases, case]):
            continue
        cases.append(case)
        provenance[key] = provenance_rows([*prior, *users, answer, *([feedback] if feedback else [])])
        if len(cases) == count:
            break
    return cases, provenance


def run(index, state, daily_calls, model, *, executable=None):
    if executable is not None:
        executable = configured_binary(executable)
    state.mkdir(parents=True, exist_ok=True)
    with writer_lock(state / 'worker'), closing(sqlite3.connect(state/'review.sqlite')) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS reviewed (id TEXT PRIMARY KEY, receipt TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS failures (at TEXT, cases TEXT, error TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS attempts (at TEXT NOT NULL)")
        now = datetime.now(timezone.utc)
        used = db.execute("SELECT count(*) FROM attempts WHERE substr(at,1,10)=?", (now.date().isoformat(),)).fetchone()[0]
        if used >= daily_calls:
            return 'Daily call limit reached'
        seen = {row[0] for row in db.execute("SELECT id FROM reviewed")}
        for (failed_ids,) in db.execute("SELECT cases FROM failures WHERE julianday(at) >= julianday('now', '-3 days')"):
            seen.update(json.loads(failed_ids))
        cases, provenance = select_cases(index, seen, 3, db)
        if not cases:
            return 'No eligible exchange'
        db.execute("INSERT INTO attempts VALUES (?)", (now.isoformat(),))
        db.commit()  # Reserve before calling the model, including failed calls.
        try:
            receipt = review(cases, state/'receipts', model, Path(__file__).with_name('behavior_reviewer.md'),
                             executable=executable)
        except Exception as exc:
            db.execute("INSERT INTO failures VALUES (?,?,?)", (now.isoformat(), json.dumps(list(provenance)), str(exc)))
            db.commit()
            raise
        snapshot = {"cases": cases, "provenance": provenance, "receipt": receipt.name}
        atomic_write(state/(receipt.stem + ".evidence.json"), json.dumps(snapshot, indent=2).encode())
        db.execute("CREATE TABLE IF NOT EXISTS receipt_bindings (filename TEXT PRIMARY KEY, sha256 TEXT NOT NULL)")
        db.execute("INSERT OR IGNORE INTO receipt_bindings VALUES (?,?)",
                   (receipt.name, hashlib.sha256(receipt.read_bytes()).hexdigest()))
        db.executemany("INSERT INTO reviewed VALUES (?,?)", [(case['id'], str(receipt)) for case in cases])
        return str(receipt)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--index', type=Path, required=True)
    p.add_argument('--state', type=Path, required=True)
    p.add_argument('--daily-calls', type=int, choices=range(0, 5), required=True)
    p.add_argument('--model', default='gpt-6.1-sol')
    args = p.parse_args()
    print(run(args.index, args.state, args.daily_calls, args.model))
