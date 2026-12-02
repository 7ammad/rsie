"""Run the RSIE loop: owner corrections in, standing corrections and a guard scorecard out.

  python -I loop.py intake [--days 3] [--no-judge]   read recent owner turns, judge them, append described mistakes
  python -I loop.py standing [--out FILE]            recurring mistakes as a short list agents read at session start
  python -I loop.py status                           guard scorecard: clean, blocked, repeats, mistakes per opportunity

Everything lives in one ledger folder: RSIE_LEDGERS, else ~/.rsie/ledgers (the folder the guard hook logs to).
  records/<agent>.jsonl   one described mistake per line (what the agent did, what was expected, its topic)
  verdicts.jsonl          every judge verdict, so a turn is judged once
  opportunities.jsonl     guard events written by guards/pretooluse.py
  fixes.json, closure-log.jsonl, judge-cost.jsonl, coverage.json

Intake reads Claude Code transcripts (~/.claude/projects) and, when chat_capture.py keeps ~/.rsie/capture.sqlite
current, Codex, Hermes and Brain Chat turns. The judge is GPT through the Codex CLI (set RSIE_CODEX to its path when
it is not on PATH). Without a judge, candidates wait; they never become records unjudged.
"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import closure  # noqa: E402
import correction_intake as ci  # noqa: E402
import improver  # noqa: E402
import ledger_intake  # noqa: E402
import surface_intake  # noqa: E402

VERDICTS = 'verdicts.jsonl'
COST_LOG = 'judge-cost.jsonl'
COVERAGE = 'coverage.json'


def ledgers_dir(value=None):
    path = Path(value or os.environ.get('RSIE_LEDGERS') or Path.home() / '.rsie' / 'ledgers')
    (path / 'records').mkdir(parents=True, exist_ok=True)
    return path


def read_jsonl(path):
    path = Path(path)
    if not path.is_file():
        return []
    return [json.loads(l) for l in path.read_text(encoding='utf-8-sig').splitlines() if l.strip()]


def load_records(ledgers):
    rows = []
    for path in sorted((Path(ledgers) / 'records').glob('*.jsonl')):
        rows.extend(read_jsonl(path))
    return ci.apply_regrades(rows, ci.load_regrades(ledgers))


def intake(ledgers, days, claude_root, capture, judge=True, judge_fn=None, daily_tokens=None):
    """Append described mistakes from recent owner turns. Returns a summary dict."""
    found, rejected = ci.candidates(claude_root, days) if Path(claude_root).is_dir() else ([], {})
    for c in found:
        c['agent'] = 'claude'
    coverage = {'claude': {'owner_turns_screened': sum(rejected.values()) + len(found)}}
    if capture and Path(capture).is_file():
        more, more_rejected, surfaces = surface_intake.capture_candidates(capture, days)
        found += more
        for reason, n in more_rejected.items():
            rejected[reason] = rejected.get(reason, 0) + n
        coverage.update(surfaces)
    unique = {}
    for c in found:
        unique.setdefault(c['id'], c)
    # A turn whose verdict is cached is never judged again; storing its records twice is a no-op (same id, same row).
    known = {rid for _, rid in ledger_intake.read_ids(ledgers / 'records')}
    cache = {v['id']: v for v in read_jsonl(ledgers / VERDICTS)}
    todo = [c for cid, c in unique.items() if cid not in known and cid not in cache]
    verdicts = {}
    if todo and judge:
        topics = {r.get('topic') for r in load_records(ledgers)}
        verdicts = (judge_fn or ci.codex_judge)(todo, known_topics=topics, cost_log=str(ledgers / COST_LOG),
                                                daily_tokens=daily_tokens, **improver.judge_kwargs())
    at = dt.datetime.now().isoformat(timespec='seconds')
    with open(ledgers / VERDICTS, 'a', encoding='utf-8', newline='\n') as stream:
        for cid, v in verdicts.items():
            stream.write(json.dumps(dict(v, id=cid, judged_at=at), ensure_ascii=False) + '\n')
    cache.update(verdicts)
    records = [r for cid, c in unique.items() if cid not in known for r in ci.records_from(c, cache.get(cid))]
    added, errors = ledger_intake.store_records(ledgers / 'records', records)
    for agent in coverage:
        coverage[agent]['candidates'] = sum(1 for c in unique.values() if c.get('agent') == agent)
    snapshot = {'at': at, 'days': days, 'surfaces': coverage}
    ledger_intake.atomic_write(ledgers / COVERAGE, json.dumps(snapshot, indent=1).encode('utf-8'))
    return {'screened_out': rejected, 'candidates': len(unique),
            'judged_real': sum(1 for c in unique if (cache.get(c) or {}).get('verdict') == 'real'),
            'pending_judge': sum(1 for c in unique if c not in known and c not in cache),
            'appended': added, 'errors': errors}


def standing(records, fixes=(), days=30, today=None, limit=15):
    """Markdown list of recurring mistakes, most recent first by count, with the latest expectation for each."""
    today = today or dt.date.today()
    since = (today - dt.timedelta(days=days)).isoformat()
    closed = {t for f in fixes if f.get('status') == 'closed' for t in (f.get('topics') or [f.get('guard')])}
    groups = {}
    for r in records:
        topic = r.get('topic') or r.get('recurrence_key')
        if not topic or topic == 'one-off' or topic in closed:
            continue
        g = groups.setdefault(topic, {'total': 0, 'recent': 0, 'latest': None})
        g['total'] += 1
        when = str(r.get('occurred_at') or '')
        g['recent'] += when >= since
        if g['latest'] is None or when >= str(g['latest'].get('occurred_at') or ''):
            g['latest'] = r
    lines = ['## Standing corrections (RSIE, %s)' % today.isoformat(),
             'Recurring mistakes the owner corrected. Check your plan against them before acting.', '']
    ranked = sorted(groups.items(), key=lambda kv: (kv[1]['recent'], kv[1]['total']), reverse=True)[:limit]
    for topic, g in ranked:
        expected = ' '.join(str(g['latest'].get('expected') or '').split())[:240]
        lines.append('- **%s** (%d in %d days, %d total): %s' % (topic, g['recent'], days, g['total'], expected))
    if not ranked:
        lines.append('- None recorded yet.')
    return '\n'.join(lines) + '\n'


def scorecard(fixes):
    head = '| Fix | Status | Clean | Blocked | Repeats | Mistakes per opportunity |\n|---|---|---|---|---|---|'
    rows = ['| %s | %s | %d | %d | %d | %s |' % (f['title'] or f['guard'], f['status'], f['clean'], f['blocked'],
                                              f['escaped'] + f['repeats'],
                                              '-' if f['mistakes_per_opportunity'] is None else '%.2f' % f['mistakes_per_opportunity'])
            for f in fixes]
    return '\n'.join([head] + rows) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--ledgers', help='ledger folder (default RSIE_LEDGERS or ~/.rsie/ledgers)')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('intake')
    p.add_argument('--days', type=int, default=3)
    p.add_argument('--claude-root', default=str(Path.home() / '.claude' / 'projects'))
    p.add_argument('--capture', default=str(Path.home() / '.rsie' / 'capture.sqlite'))
    p.add_argument('--no-judge', action='store_true', help='screen only; candidates wait for a later judged run')
    p.add_argument('--daily-tokens', type=int, default=int(os.environ.get('RSIE_JUDGE_DAILY_TOKENS') or 1_000_000))
    p = sub.add_parser('standing')
    p.add_argument('--days', type=int, default=30)
    p.add_argument('--out', help='write the list here (for example a file your CLAUDE.md or AGENTS.md imports)')
    sub.add_parser('status')
    a = ap.parse_args(argv)
    ledgers = ledgers_dir(a.ledgers)
    if a.cmd == 'intake':
        result = intake(ledgers, a.days, a.claude_root, a.capture, judge=not a.no_judge, daily_tokens=a.daily_tokens)
        print('intake: %d screened out, %d candidate(s), %d judged real, %d waiting for the judge, %d appended'
              % (sum(result['screened_out'].values()), result['candidates'], result['judged_real'],
                 result['pending_judge'], result['appended']))
        for index, error in result['errors']:
            print('record %d: %s' % (index, error), file=sys.stderr)
        return 1 if result['errors'] else 0
    records = load_records(ledgers)
    fixes = closure.evaluate(ledgers, records)
    if a.cmd == 'standing':
        reg ={f['guard']: f.get('topics') or [f['guard']] for f in closure.load_registry()}
        text = standing(records, [dict(f, topics=reg.get(f['guard'])) for f in fixes], days=a.days)
        if a.out:
            Path(a.out).write_text(text, encoding='utf-8')
        else:
            sys.stdout.write(text)
        return 0
    sys.stdout.write(scorecard(fixes))
    return 0


if __name__ == '__main__':
    sys.exit(main())
