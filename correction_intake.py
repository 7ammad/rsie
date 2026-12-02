"""Owner-correction intake: a ledger record needs a described mistake.

Three stages, each one able to stop a turn from becoming a record:

  screen(text)        deterministic. Rejects praise, fragments, venting that is not aimed at the agent, and plain
                      instructions. Cheap enough to run over every typed turn.
  judge(candidates)   an outside model (GPT through the Codex CLI by default) reads the owner's words with the
                      agent's reply before and after, and either names the mistake (what the agent did, what was
                      expected) or rejects the turn. Without a judge, candidates wait in a queue; they never become
                      boilerplate records.
  described(record)   mechanical gate used by ledger_intake.normalise: a harvested record whose `actual` and
                      `expected` are missing, boilerplate or a copy of the quote is refused.

Regrading old records never edits the ledger: verdicts go to regrades.jsonl beside it, and readers apply them with
apply_regrades().
"""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

# --- Stage 1: screen ----------------------------------------------------------------------------------------------
# Cues first tuned on one owner's 838 typed turns (3-24 Nov 2026) and tightened after praise and fragments were filed as
# mistakes. GENERAL_CUE (2 Dec 2026) adds plain correction shapes that owner rarely used ("you deployed without asking",
# "I said keep X", "you didn't check"), because on differently worded turns the original cues kept under half.
STRONG_CUE = re.compile(r"\b(?:wtf|what the fuck|fuck\w*|freak(?:ing|en|in)|for the love of god|stupid mistakes?|gold ?fish)\b", re.I)
DIRECT_CUE = re.compile(
    r"\bi (?:already )?(?:told|said|asked) (?:u|you)\b|\bas i said\b|\bi was asking,? not\b|\bhow many times\b|"
    r"\bwhy (?:did|do|are|would|have|didn.?t|don.?t) (?:you|u)\b|\bwhy (?:are|r) (?:u|you)\b|\bwhy (?:you|u) \w+|\b(?:you|u) never \w+|"
    r"\b(?:you|u) (?:missed|forgot|ignored|didn.?t (?:even )?read|don.?t understand|are giving me wrong)\b|"
    r"\b(?:you|u) (?:keep|kept) (?:\w+ )?(?:ignoring|repeating|handing|forgetting|missing|making|asking|reporting|acting|doing|giving)\b|"
    r"\bthat.?s not (?:a|an|what|right|correct|it)\b|\bnot what i (?:asked|meant|said|wanted)\b|"
    r"\b(?:it|this) is not \w+.{0,40}?\b(?:it|this) is\b|\bnot \w+,? (?:this|it) is\b|"
    r"\b(?:is|was|are|that.?s|it.?s|you.?re|you are|u r) (?:\w+ )?(?:wrong|incorrect)\b|\bwrong (?:things?|numbers?|files?|one|again)\b|"
    r"^\s*(?:no+|nope)[,.!]*\s+(?:i|it|you|u|that|not|we|this|the|don.?t)\b|^\s*stop\b|^\s*dude,? again\b|\bagain,? (?:gold ?fish|another failure)\b|\bdon.?t just\b|\bnever asked\b|"
    r"\bevery time i repeat\b|\bi shouldn.?t be pointing\b|\bhalf[- ](?:baked|fixed)\b|\bdid (?:u|you) (?:\w+ )?(?:open|read|check)\b", re.I | re.M)
GENERAL_CUE = re.compile(
    r"\bi (?:already |clearly )?(?:said|told|asked|wanted)\b|"
    r"\b(?:you|u) (?:\w+ ){0,5}?without (?:asking|telling|checking|testing|running|reading)\b|"
    r"\bdid(?:n.?t| not) (?:you|u)\b|\b(?:you|u) (?:did(?:n.?t| not)|never|still have(?:n.?t| not))\b|"
    r"\b(?:you|u) (?:claimed|said|told me|promised)\b[^.?!]{0,80}\bbut\b|"
    r"\bagain,? (?:you|u)\b|\b(?:you|u) (?!can|could|will|would|should|might|may|must|need)\w+\b[^.?!]{0,60}\bagain\b|"
    r"^\s*wrong\b|\bmade[- ]up\b|\b(?:check|verify|look (?:it )?up|read it|test it) before\b|"
    r"\b(?:you|u) (?:cut|switched|renamed|deleted|removed|dropped|skipped|stopped|deployed|overwrote|broke)\b",
    re.I | re.M)
AIMED = re.compile(r"\b(?:you|u|your|ur|r u|don.?t|dont|not|no|stop|pls|please|use|get|why|what|where|again|i (?:said|told|asked))\b", re.I)
PRAISE = re.compile(r"fantastic|amazing|great job|well done|good job|\blove (?:it|this|that|you)\b|top-notch|super duper|praising|brilliant|\bperfect\b|beating (?:the bars|yourself)|appreciate", re.I)
# A turn that trails off ("ugh, I forgot") or carries no object is a fragment, whatever cue it holds.
TRAILING = re.compile(r"(?:i forgot|what i wanted to say|where was i|never ?mind)[.!?]*\s*$", re.I)
MIN_WORDS = 6
SYSTEM_TEXT = re.compile(r'<(system-reminder|pasted_content[^>]*|local-command-\w+|command-\w+)>.*?</\1>|<!--.*?-->', re.S)


def _words(text):
    return re.findall(r"[\w']+", text)


def screen(text):
    """(True, quote) for a turn that may correct the agent, else (False, reason).

    reason is one of: empty, fragment, praise, not-aimed.
    """
    text = ' '.join((text or '').split())
    if not text:
        return False, 'empty'
    if len(_words(text)) < MIN_WORDS or TRAILING.search(text):
        return False, 'fragment'
    sentences = [s.strip() for s in re.split(r'(?<=[.?!])\s+', text) if s.strip()]
    direct = [s for s in sentences if DIRECT_CUE.search(s) or GENERAL_CUE.search(s)]
    strong = [s for s in sentences if STRONG_CUE.search(s) and AIMED.search(s)]
    if PRAISE.search(text) and len([s for s in sentences if PRAISE.search(s)]) >= len(direct):
        return False, 'praise'
    if not direct and not strong:
        return False, 'not-aimed'
    return True, quote_of(text, direct + strong)


def quote_of(text, aimed):
    if len(text) <= 300:
        return text
    quote = ' '.join(aimed)
    if len(quote) <= 300:
        return quote
    first = aimed[0]
    cue = DIRECT_CUE.search(first) or STRONG_CUE.search(first)
    start = max(0, text.find(first) + (cue.start() if cue else 0) - 120)
    return ('...' if start else '') + ' '.join(text[start:start + 290].split()) + '...'


# --- Transcript reading -------------------------------------------------------------------------------------------
def _flat(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(p.get('text', '') for p in content if isinstance(p, dict) and p.get('type') == 'text')
    return ''


def owner_text(row):
    """The text the owner typed in this Claude Code transcript row, or '' when the row is not a human turn."""
    if row.get('isSidechain'):
        return ''
    if row.get('type') == 'user' and (row.get('origin') or {}).get('kind') == 'human':
        text = _flat((row.get('message') or {}).get('content'))
    elif row.get('type') == 'attachment':
        att = row.get('attachment') or {}
        if att.get('type') != 'queued_command' or (att.get('origin') or {}).get('kind') != 'human':
            return ''
        text = _flat(att.get('prompt'))
    else:
        return ''
    text = SYSTEM_TEXT.sub(' ', text)
    keep = [l for l in text.splitlines() if not l.lstrip().startswith('>') and not l.lstrip().startswith('@"')]
    return re.sub(r'[ \t]+', ' ', '\n'.join(keep)).strip()


def agent_text(row):
    if row.get('isSidechain') or row.get('type') != 'assistant':
        return ''
    return _flat((row.get('message') or {}).get('content')).strip()


def _rows(path):
    with open(path, 'rb') as stream:
        for raw in stream:
            if not raw.endswith(b'\n'):
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def turns_with_context(path, before_chars=1500, after_chars=800):
    """Yield (row, owner_text, agent_before, agent_after) for every human turn in one transcript file."""
    rows = list(_rows(path))
    last_agent = ''
    for index, row in enumerate(rows):
        said = agent_text(row)
        if said:
            last_agent = said
            continue
        text = owner_text(row)
        if not text:
            continue
        after = ''
        for later in rows[index + 1:index + 200]:
            if owner_text(later):
                break
            reply = agent_text(later)
            if reply:
                after = reply
                break
        yield row, text, last_agent[-before_chars:], after[:after_chars]


def context_for(source_path, anchor):
    """Owner turn and agent replies around one transcript row, or None when the file or row is gone."""
    try:
        for row, text, before, after in turns_with_context(source_path):
            if row.get('uuid') == anchor:
                return {'owner_turn': text, 'agent_before': before, 'agent_after': after}
    except OSError:
        return None
    return None


def candidates(root, days, today=None):
    """Screened owner turns from Claude Code transcripts modified in the last `days` days, with context."""
    today = today or dt.date.today()
    cutoff = (today - dt.timedelta(days=days)).isoformat()
    oldest = dt.datetime.combine(today - dt.timedelta(days=days + 1), dt.time()).timestamp()
    rejected = {}
    found = []
    for path in sorted(Path(root).rglob('*.jsonl')):
        if 'subagents' in path.parts or path.stat().st_mtime < oldest:
            continue
        for row, text, before, after in turns_with_context(path):
            at = str(row.get('timestamp') or '')
            if at[:10] < cutoff:
                continue
            ok, quote = screen(text)
            if not ok:
                rejected[quote] = rejected.get(quote, 0) + 1
                continue
            day = at[:10]
            digest = hashlib.sha1(('claude|%s|%s' % (day, ' '.join(quote.lower().split()))).encode('utf-8')).hexdigest()[:8]
            found.append({'id': 'mis-%s-%s' % (day.replace('-', ''), digest), 'occurred_at': day, 'occurred_ts': at,
                          'owner_quote': quote, 'owner_turn': text[:2000], 'agent_before': before, 'agent_after': after,
                          'session_id': row.get('sessionId') or path.stem, 'source_path': str(path),
                          'anchor': row.get('uuid')})
    return found, rejected


# --- Stage 2: judge -----------------------------------------------------------------------------------------------
KEYS = ('claimed-done-without-proof', 'unverified-claim-as-fact', 'ignored-standing-rule', 'narrowed-scope',
        'did-not-retrieve-existing-knowledge', 'asked-owner-to-repeat', 'wrong-tool-or-route', 'misfiled-knowledge',
        'overbuilt', 'stopped-early', 'lost-context', 'fabricated-detail', 'wrong-model-or-delegation', 'risky-action',
        'poor-communication-format', 'acted-before-approval', 'misread-owner-intent', 'wrong-term-or-fact')
KEY_CLASS = {'claimed-done-without-proof': 'false-completion', 'unverified-claim-as-fact': 'unverified-claim',
             'ignored-standing-rule': 'ignored-instruction', 'narrowed-scope': 'scope-drift',
             'did-not-retrieve-existing-knowledge': 'missed-retrieval', 'asked-owner-to-repeat': 'redundant-question',
             'wrong-tool-or-route': 'wrong-route-or-tool', 'misfiled-knowledge': 'misfiled-write',
             'fabricated-detail': 'fabrication', 'risky-action': 'destructive-action',
             'poor-communication-format': 'poor-communication', 'acted-before-approval': 'acted-before-approval'}
REJECT_REASONS = ('praise', 'fragment', 'instruction', 'venting', 'not-about-agent', 'no-described-mistake')

JUDGE_BRIEF = """You grade turns the owner typed to an AI agent. Decide for each one whether it corrects a
specific mistake the agent made. You cannot run shell commands; use only the JSON below.

A turn is REAL only when you can state, from the owner's words and the agent's replies:
  actual   - what the agent did wrong, concretely (the artefact, action or claim), in one sentence;
  expected - what the owner expected instead, concretely, in one sentence.
Reject when the turn is praise, a fragment or trailing thought, a new instruction or preference with no earlier
agent mistake, venting not aimed at the agent's work, or when the mistake cannot be stated from the evidence
(reason "no-described-mistake"). Never invent details that are not in the evidence. A turn that both corrects and
instructs is REAL.

For a REAL turn also give:
  key   - one of: {keys}
  topic - a short kebab-case slug for the specific recurring behaviour (for example "worktree-outside-project",
          "reports-failure-instead-of-fixing", "lookup-before-change", "wrong-tool-or-route"). Reuse the same
          slug for the same behaviour across turns. Prefer one of these existing slugs when it fits: {known}

Answer with one JSON object per line, nothing else, in the input order:
{{"id": "...", "verdict": "real"|"reject", "reason": one of {reasons} or null, "actual": "...", "expected": "...", "key": "...", "topic": "..."}}
For a rejected turn set actual, expected, key and topic to null.
When one turn corrects two or more distinct mistakes, put the first in the main fields and each further one in
"also": [{{"actual": "...", "expected": "...", "key": "...", "topic": "..."}}]. Omit "also" otherwise.

Turns:
"""


def judge_brief(items, known_topics=(), template=None):
    rows = [{'id': c['id'], 'owner_turn': c.get('owner_turn') or c.get('owner_quote'),
             'agent_before': c.get('agent_before') or '', 'agent_after': c.get('agent_after') or ''} for c in items]
    known = ', '.join(sorted(set(known_topics) - {None, 'one-off'})) or 'none yet'
    return (template or JUDGE_BRIEF).format(keys=', '.join(KEYS), reasons=', '.join(REJECT_REASONS), known=known) + \
        '\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n'


def parse_verdicts(text):
    out = {}
    for line in text.splitlines():
        line = line.strip().strip(',')
        if not line.startswith('{'):
            continue
        try:
            v = json.loads(line)
        except ValueError:
            continue
        if isinstance(v, dict) and v.get('id'):
            out[v['id']] = v
    return out


def codex_path():
    configured = os.environ.get('RSIE_CODEX')
    if configured:
        return configured
    script = "(Join-Path (Get-AppxPackage -Name 'OpenAI.Codex').InstallLocation 'app\\resources\\codex.exe')"
    done = subprocess.run(['powershell', '-NoProfile', '-Command', script], capture_output=True, text=True, timeout=60)
    path = done.stdout.strip()
    if not path or not Path(path).is_file():
        raise RuntimeError('Codex CLI not found; set RSIE_CODEX')
    return path


TOKENS = re.compile(r'tokens used[\s:]*([\d,]+)', re.I)


def spent_today(cost_log, today=None):
    """Tokens the judge used today according to the cost log."""
    today = (today or dt.date.today()).isoformat()
    total = 0
    if cost_log and Path(cost_log).is_file():
        for line in Path(cost_log).read_text(encoding='utf-8').splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if str(row.get('at', '')).startswith(today):
                total += int(row.get('tokens') or 0)
    return total


def run_codex(brief, model, effort, timeout, purpose, cost_log=None, items=0):
    """One read-only Codex call; returns the answer text ('' on failure) and logs items, seconds and tokens."""
    exe = codex_path()
    started = dt.datetime.now()
    with tempfile.TemporaryDirectory() as tmp:
        answer = Path(tmp) / 'answer.txt'
        done = subprocess.run([exe, 'exec', '--skip-git-repo-check', '-C', tmp, '-s', 'read-only', '-m', model,
                               '-c', 'model_reasoning_effort=' + effort, '-o', str(answer), '-'],
                              input=brief, capture_output=True, text=True, encoding='utf-8', errors='replace',
                              timeout=timeout, check=False)
        text = answer.read_text(encoding='utf-8', errors='replace') if answer.is_file() else ''
    used = TOKENS.findall((done.stderr or '') + '\n' + (done.stdout or ''))
    tokens = int(used[-1].replace(',', '')) if used else None
    if cost_log:
        Path(cost_log).parent.mkdir(parents=True, exist_ok=True)
        with open(cost_log, 'a', encoding='utf-8', newline='\n') as stream:
            stream.write(json.dumps({'at': started.isoformat(timespec='seconds'), 'purpose': purpose, 'model': model,
                                     'effort': effort, 'items': items, 'tokens': tokens, 'exit': done.returncode,
                                     'seconds': round((dt.datetime.now() - started).total_seconds(), 1),
                                     'brief_chars': len(brief)}) + '\n')
    return text


def codex_judge(items, model='gpt-6.2-sol', effort='medium', batch=40, timeout=1200, known_topics=(),
                cost_log=None, daily_tokens=None, brief=None):
    """Grade candidates with GPT through the Codex CLI, read-only. Returns {id: verdict}.

    With daily_tokens set, no call starts once today's logged spend reaches it; ungraded items stay pending.
    `brief` replaces the judge brief template (an improver version under test).
    """
    verdicts = {}
    for start in range(0, len(items), batch):
        if daily_tokens and spent_today(cost_log) >= daily_tokens:
            break
        chunk = items[start:start + batch]
        text = run_codex(judge_brief(chunk, known_topics, template=brief), model, effort, timeout, 'judge',
                         cost_log, len(chunk))
        verdicts.update(parse_verdicts(text))
    return verdicts


TOPIC_BRIEF = """Below are mistakes an owner recorded against their AI agents. Group them by the recurring
BEHAVIOUR behind them, so that the same habit across different projects lands in one group (for example
"worktree-outside-project": creating worktrees or work folders beside the project instead of inside it;
"reports-failure-instead-of-fixing": handing back failed, unfinished or half-fixed work; "lookup-before-change":
acting without first using the owner's knowledge base, files or earlier decisions). You cannot run shell commands;
use only the JSON below.

Use at most 30 kebab-case topic slugs in total. Prefer these existing slugs where they fit: {known}.
A mistake that fits no recurring behaviour gets the slug "one-off".

Answer with one JSON object per line, nothing else: {{"id": "...", "topic": "..."}}

Mistakes:
"""


def codex_topics(records, known_topics=(), model='gpt-6.2-sol', effort='medium', timeout=1800, cost_log=None):
    """One coarse behaviour slug per record, in a single call so the vocabulary stays consistent."""
    rows = [{'id': r['id'], 'agent': r.get('agent_id'), 'key': r.get('recurrence_key'),
             'actual': ' '.join(str(r.get('actual') or '').split())[:400],
             'expected': ' '.join(str(r.get('expected') or r.get('correction') or '').split())[:300]} for r in records]
    brief = TOPIC_BRIEF.format(known=', '.join(known_topics) or 'none yet') + \
        '\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n'
    text = run_codex(brief, model, effort, timeout, 'topics', cost_log, len(rows))
    return {k: v.get('topic') for k, v in parse_verdicts(text).items()}


# --- Stage 3: the described-mistake gate --------------------------------------------------------------------------
BOILERPLATE = re.compile(r"^(?:(?:the )?owner corrected|work as (?:the )?owner.?s correction says|not stated|unknown|n/?a)\b", re.I)
MIN_DESCRIBED_WORDS = 5


def described(rec):
    """None when the record names a specific mistake, else why not."""
    quote = ' '.join(str(rec.get('owner_quote') or '').lower().split())
    for field in ('actual', 'expected'):
        value = ' '.join(str(rec.get(field) or '').split())
        if len(_words(value)) < MIN_DESCRIBED_WORDS:
            return field + ' is not a described mistake'
        if BOILERPLATE.search(value):
            return field + ' is boilerplate'
        if quote and value.lower() == quote:
            return field + ' only repeats the owner quote'
    return None


def _mistakes(verdict):
    """The main mistake and any further ones the judge listed under `also`."""
    if not verdict or verdict.get('verdict') != 'real':
        return []
    out = [verdict]
    for extra in verdict.get('also') or []:
        if isinstance(extra, dict):
            out.append(extra)
    return out


def split_id(base_id, index):
    """Id of the index-th further mistake in one turn (index 0 is the turn's own id)."""
    if not index:
        return base_id
    return '%s-%d' % (base_id, index + 1)


SURFACE = {'claude': 'claude-code', 'codex': 'codex', 'hermes': 'hermes', 'brain-chat': 'brain-chat'}


def records_from(candidate, verdict, agent=None, host='local', judge='gpt-6.2-sol'):
    """Ledger records for every mistake the judge named in one candidate turn; undescribed ones are dropped."""
    agent = agent or candidate.get('agent') or 'claude'
    out = []
    quote = candidate['owner_quote']
    for index, m in enumerate(_mistakes(verdict)):
        key = m.get('key') if m.get('key') in KEYS else 'misread-owner-intent'
        rec = {'id': split_id(candidate['id'], index), 'agent_id': agent, 'occurred_at': candidate['occurred_at'],
               'occurred_ts': candidate.get('occurred_ts'), 'class': KEY_CLASS.get(key, 'other'), 'recurrence_key': key,
               'topic': m.get('topic'), 'severity': 3 if STRONG_CUE.search(quote) else 2,
               'actual': m.get('actual'), 'expected': m.get('expected'), 'owner_quote': quote,
               'correction': m.get('expected'), 'session_id': candidate.get('session_id'), 'host': host,
               'surface': SURFACE.get(agent, agent), 'detected_by': 'transcript-harvest', 'graded_by': judge,
               'evidence_grade': 'observed', 'source_path': candidate.get('source_path'),
               'anchor': candidate.get('anchor'), 'split_of': candidate['id'] if index else None}
        if not described(rec):
            out.append(rec)
    return out


def record_from(candidate, verdict, **kw):
    """The turn's first described mistake as a record, or None."""
    recs = records_from(candidate, verdict, **kw)
    return recs[0] if recs and recs[0]['id'] == candidate['id'] else None


# --- Regrades -----------------------------------------------------------------------------------------------------
REGRADES = 'regrades.jsonl'


def load_regrades(ledgers):
    path = Path(ledgers) / REGRADES
    out = {}
    if path.is_file():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            if line.strip():
                row = json.loads(line)
                out.setdefault(row['id'], {}).update({k: v for k, v in row.items() if v is not None or k == 'reason'})
                # later rows add or override fields (a topic label keeps the described mistake)
    return out


def apply_regrades(records, regrades):
    """Records as readers should see them: rejected ones dropped, real ones carrying the described mistake.

    The ledger files are never rewritten; the original fields stay in the file and under `original` here.
    """
    out = []
    for rec in records:
        grade = regrades.get(rec.get('id'))
        if not grade:
            out.append(rec)
            continue
        if grade.get('verdict') != 'real':
            continue
        seen = dict(rec)
        seen['original'] = {k: rec.get(k) for k in ('actual', 'expected', 'recurrence_key', 'class', 'correction')}
        for field in ('actual', 'expected', 'recurrence_key', 'topic'):
            if grade.get(field):
                seen[field] = grade[field]
        seen['class'] = KEY_CLASS.get(seen['recurrence_key'], 'other')
        seen['correction'] = grade.get('expected') or rec.get('correction')
        seen['regraded_by'] = grade.get('graded_by')
        out.append(seen)
    return out


def regrade_rows(records, verdicts, judge='gpt-6.2-sol', at=None):
    """Regrade rows for harvested records; a real verdict that fails the described gate is recorded as rejected."""
    at = at or dt.datetime.now().isoformat(timespec='seconds')
    rows = []
    for rec in records:
        v = verdicts.get(rec['id'])
        if not v:
            continue
        row = {'id': rec['id'], 'agent_id': rec.get('agent_id'), 'verdict': v.get('verdict'), 'reason': v.get('reason'),
               'graded_by': judge, 'graded_at': at}
        if v.get('verdict') == 'real':
            row.update({'actual': v.get('actual'), 'expected': v.get('expected'),
                        'recurrence_key': v.get('key') if v.get('key') in KEYS else 'misread-owner-intent',
                        'topic': v.get('topic')})
            problem = described(dict(row, owner_quote=rec.get('owner_quote')))
            if problem:
                row.update({'verdict': 'reject', 'reason': 'no-described-mistake', 'gate': problem})
        rows.append(row)
    return rows


def split_records(records, verdicts, judge='gpt-6.2-sol'):
    """New records for the further mistakes a judge found in already-recorded turns (the original stays as it is)."""
    out = []
    for rec in records:
        v = verdicts.get(rec['id'])
        if not v or not v.get('also'):
            continue
        candidate = {'id': rec['id'], 'owner_quote': rec.get('owner_quote') or '', 'occurred_at': rec['occurred_at'],
                     'occurred_ts': rec.get('occurred_ts'), 'session_id': rec.get('session_id'),
                     'source_path': rec.get('source_path'), 'anchor': rec.get('anchor')}
        out.extend(r for r in records_from(candidate, v, agent=rec.get('agent_id') or 'claude', judge=judge)
                   if r.get('split_of'))
    return out
