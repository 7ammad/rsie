"""Owner corrections from every captured surface (Codex, Hermes, Brain Chat), through the same judged intake.

chat_capture.py indexes typed turns from each surface in ~/.rsie/capture.sqlite with a pointer into the source
(a byte offset in a JSONL transcript, or a message id in Hermes's database). This module reads each owner turn back
from its source, adds the agent's reply before and after it, and hands it to correction_intake: screen, judge,
described-mistake gate. Claude keeps its own richer reader (correction_intake.candidates).

Sessions a program started (Codex `exec` runs such as the RSIE judge itself, and subagent threads) are not the owner
typing and are skipped.
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from contextlib import closing

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import chat_capture  # noqa: E402
import correction_intake as ci  # noqa: E402

SURFACES = ('codex', 'hermes', 'brain-chat')
_AUTOMATED = {}


def automated(agent, source):
    """True for a Codex session started by a program (exec) or another agent (subagent thread)."""
    if agent != 'codex':
        return False
    if source not in _AUTOMATED:
        verdict = False
        try:
            with open(source, 'rb') as stream:
                first = json.loads(stream.readline())
            meta = first.get('payload') or {}
            origin = meta.get('source')
            verdict = origin == 'exec' or (isinstance(origin, dict) and 'subagent' in origin) \
                or meta.get('originator') == 'codex_exec'
        except (OSError, ValueError, AttributeError):
            verdict = False
        _AUTOMATED[source] = verdict
    return _AUTOMATED[source]


def turn_text(agent, source, locator):
    """The text of one captured turn, read back from its source, or '' when it is gone."""
    try:
        if agent == 'hermes':
            uri = Path(source).resolve().as_uri() + '?mode=ro'
            with closing(sqlite3.connect(uri, uri=True)) as db:
                row = db.execute('SELECT content FROM messages WHERE id=?', (locator,)).fetchone()
            return chat_capture.hermes_text(row[0]) if row and isinstance(row[0], str) else ''
        with open(source, 'rb') as stream:
            stream.seek(int(locator))
            row = json.loads(stream.readline())
        turn = chat_capture.decode_turn(agent, row, Path(source).stem)
        return turn[3] if turn else ''
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return ''


def capture_candidates(capture_db, days, today=None, agents=SURFACES):
    """Screened owner turns from the captured surfaces in the last `days` days, with the agent's replies around them.

    Returns (candidates, rejected-by-reason, coverage) where coverage counts owner turns read per surface.
    """
    today = today or dt.date.today()
    since = (today - dt.timedelta(days=days)).isoformat()
    uri = Path(capture_db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        rows = db.execute('SELECT agent, session, source, locator, role, at FROM turns WHERE at >= ? AND agent IN (%s) '
                          'ORDER BY agent, session, at' % ','.join('?' * len(agents)), (since, *agents)).fetchall()
    by_session = {}
    for agent, session, source, locator, role, at in rows:
        by_session.setdefault((agent, session), []).append((source, locator, role, at))
    found, rejected = [], {}
    coverage = {a: {'owner_turns': 0, 'automated_skipped': 0, 'unreadable': 0} for a in agents}
    for (agent, session), turns in by_session.items():
        for index, (source, locator, role, at) in enumerate(turns):
            if role != 'user':
                continue
            if automated(agent, source):
                coverage[agent]['automated_skipped'] += 1
                continue
            text = turn_text(agent, source, locator)
            if not text:
                coverage[agent]['unreadable'] += 1
                continue
            coverage[agent]['owner_turns'] += 1
            ok, quote = ci.screen(text)
            if not ok:
                rejected[quote] = rejected.get(quote, 0) + 1
                continue
            before = next((turn_text(agent, *t[:2]) for t in reversed(turns[:index]) if t[2] == 'assistant'), '')
            after = next((turn_text(agent, *t[:2]) for t in turns[index + 1:] if t[2] == 'assistant'), '')
            day = at[:10]
            digest = hashlib.sha1(('%s|%s|%s' % (agent, day, ' '.join(quote.lower().split()))).encode('utf-8')).hexdigest()[:8]
            found.append({'id': 'mis-%s-%s' % (day.replace('-', ''), digest), 'agent': agent, 'occurred_at': day,
                          'occurred_ts': at, 'owner_quote': quote, 'owner_turn': text[:2000],
                          'agent_before': before[-1500:], 'agent_after': after[:800], 'session_id': session,
                          'source_path': source, 'anchor': str(locator)})
    return found, rejected, coverage
