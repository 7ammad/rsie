"""Closure: a fix is closed only by evidence that the mistake stopped, never by elapsed time or by being marked.

A fix links ledger records (listed ids, plus any later record with the same topic) to a mechanical guard. The guard
logs every relevant opportunity to opportunities.jsonl:
  clean     the agent did the right thing where the old mistake was possible
  block     the agent attempted the old mistake and the guard refused it (caught, did not reach the owner)
  escaped   the mistake got past the guard (an audit found it, or the agent pushed through a soft guard)
A new real ledger record on the fix's topic after the guard went in is a repeat, like `escaped`.

Status, walked in time order from the install time:
  guarded   installed, fewer than close_after clean opportunities in a row since the last repeat
  closed    close_after clean opportunities with no repeat
  reopened  a repeat after the fix had closed; closes again after close_after more clean opportunities
A block does not reset the streak (the guard did its job) but counts as a mistake per opportunity.

Records are never edited: readers apply the status with overlay(), and every status change is appended to
closure-log.jsonl so history survives.
"""
import datetime as dt
import json
from pathlib import Path

REGISTRY = Path(__file__).resolve().parent / 'guards' / 'registry.json'
REPEAT_OUTCOMES = {'escaped'}


def load_registry(path=REGISTRY):
    return json.loads(Path(path).read_text(encoding='utf-8'))['fixes']


def load_events(ledgers):
    path = Path(ledgers) / 'opportunities.jsonl'
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding='utf-8-sig').splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def _ts(value):
    """Comparable UTC timestamp string from an ISO time or a bare date."""
    if not value:
        return ''
    text = str(value)
    if len(text) == 10:
        return text + 'T00:00:00+00:00'
    try:
        parsed = dt.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).isoformat(timespec='seconds')


def linked_records(fix, records):
    ids = set(fix.get('records') or [])
    topics = set(fix.get('topics') or [])
    return [r for r in records if r.get('id') in ids or (r.get('topic') and r.get('topic') in topics)]


def status(fix, records, events):
    """Status and measures for one fix."""
    need = int(fix.get('close_after', 5))
    linked = linked_records(fix, records)
    if not str(fix.get('installed_at') or '')[:1].isdigit():
        return {'guard': fix['guard'], 'title': fix.get('title'), 'layer': fix.get('layer'), 'status': 'not installed',
                'installed_at': None, 'close_after': need, 'clean_streak': 0, 'records': [r['id'] for r in linked],
                'records_before_guard': len(linked), 'opportunities': 0, 'clean': 0, 'blocked': 0, 'escaped': 0,
                'repeats': 0, 'mistakes': 0, 'mistakes_per_opportunity': None, 'escapes_per_opportunity': None,
                'changes': []}
    installed = _ts(fix['installed_at'])
    timeline = []
    # A `void` event cancels one logged event (matched by guard, time and session) that was wrongly counted.
    voided = {(e.get('guard'), _ts(e.get('voids_at')), e.get('voids_session')) for e in events if e.get('outcome') == 'void'}
    for e in events:
        if (e.get('guard'), _ts(e.get('at')), e.get('session_id')) in voided:
            continue
        if e.get('guard') == fix['guard'] and _ts(e.get('at')) >= installed and e.get('outcome') in ('clean', 'block', 'escaped'):
            timeline.append((_ts(e.get('at')), e['outcome'], e.get('detail')))
    for r in linked:
        at = _ts(r.get('occurred_ts') or r.get('occurred_at'))
        if at >= installed and r.get('id') not in set(fix.get('records') or []):
            timeline.append((at, 'repeat', r.get('id')))
    timeline.sort(key=lambda t: t[0])
    state, streak, closed_once, changes = 'guarded', 0, False, []
    counts = {'clean': 0, 'block': 0, 'escaped': 0, 'repeat': 0}
    for at, outcome, detail in timeline:
        counts[outcome] += 1
        if outcome == 'clean':
            streak += 1
            if streak >= need and state != 'closed':
                state, closed_once = 'closed', True
                changes.append({'at': at, 'status': 'closed', 'after_clean': streak})
        elif outcome in ('escaped', 'repeat'):
            streak = 0
            new = 'reopened' if closed_once else 'guarded'
            changes.append({'at': at, 'status': new, 'because': outcome, 'detail': detail})
            state = new
    opportunities = counts['clean'] + counts['block'] + counts['escaped']
    mistakes = counts['block'] + counts['escaped'] + counts['repeat']
    return {'guard': fix['guard'], 'title': fix.get('title'), 'layer': fix.get('layer'), 'status': state,
            'installed_at': fix['installed_at'], 'close_after': need, 'clean_streak': streak,
            'records': [r['id'] for r in linked], 'records_before_guard': sum(1 for r in linked if _ts(r.get('occurred_ts') or r.get('occurred_at')) < installed),
            'opportunities': opportunities, 'clean': counts['clean'], 'blocked': counts['block'],
            'escaped': counts['escaped'], 'repeats': counts['repeat'], 'mistakes': mistakes,
            'mistakes_per_opportunity': round(mistakes / opportunities, 3) if opportunities else None,
            'escapes_per_opportunity': round((counts['escaped'] + counts['repeat']) / opportunities, 3) if opportunities else None,
            'changes': changes}


def evaluate(ledgers, records, registry=None):
    """Status of every fix; writes fixes.json and appends status changes not yet logged to closure-log.jsonl."""
    fixes = registry if registry is not None else load_registry()
    events = load_events(ledgers)
    result = [status(f, records, events) for f in fixes]
    root = Path(ledgers)
    log = root / 'closure-log.jsonl'
    seen = set()
    if log.is_file():
        for line in log.read_text(encoding='utf-8').splitlines():
            if line.strip():
                row = json.loads(line)
                seen.add((row['guard'], row['at'], row['status']))
    with open(log, 'a', encoding='utf-8', newline='\n') as stream:
        for fix in result:
            for change in fix['changes']:
                if (fix['guard'], change['at'], change['status']) not in seen:
                    stream.write(json.dumps(dict(change, guard=fix['guard']), ensure_ascii=False) + '\n')
    tmp = root / 'fixes.json.tmp'
    tmp.write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding='utf-8')
    tmp.replace(root / 'fixes.json')
    return result


def overlay(records, fixes):
    """Records with the status their fix earned (closed / guarded / reopened); unlinked records unchanged."""
    by_id = {}
    for fix in fixes:
        for rid in fix['records']:
            by_id[rid] = fix
    out = []
    for r in records:
        fix = by_id.get(r.get('id'))
        if fix and r.get('status') in (None, 'open', 'corrected', 'guarded', 'closed', 'reopened'):
            r = dict(r, status=fix['status'], fix=fix['guard'])
        out.append(r)
    return out


def record_escapes(ledgers, guard, escapes, key='worktree'):
    """Append audit findings as `escaped` opportunities, once per finding."""
    path = Path(ledgers) / 'opportunities.jsonl'
    known = {e.get('detail') for e in load_events(ledgers) if e.get('guard') == guard and e.get('outcome') == 'escaped'}
    added = 0
    with open(path, 'a', encoding='utf-8', newline='\n') as stream:
        for item in escapes:
            detail = item[key]
            if detail in known:
                continue
            at = dt.datetime.fromtimestamp(item['created'], dt.timezone.utc) if item.get('created') else dt.datetime.now(dt.timezone.utc)
            stream.write(json.dumps({'at': at.isoformat(timespec='seconds'), 'guard': guard, 'outcome': 'escaped',
                                     'agent': 'unknown', 'detail': detail, 'found_by': 'audit'}) + '\n')
            added += 1
    return added
