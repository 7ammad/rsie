"""Guards for two recurring owner corrections that text rules did not stop.

reports-failure-instead-of-fixing
    The owner keeps receiving failed, unfinished or half-fixed work presented as a report.
    On the app's wrap_up call, a recap that hands back unfinished or failed work without blocked:true is refused
    once per session-turn with the instruction to finish it or name the blocker. A resend passes (honest reporting
    stays possible) and is logged as `escaped`, because the unfinished work then reaches the owner.
    The same check reads the closing message at Stop.

lookup-before-change
    The agent acts without consulting the owner's knowledge base (notes, earlier decisions, house rules).
    The first file edit, file write or agent launch of a session is refused when the session has not called a lookup
    tool yet. Once per session; subagents are skipped (their brief carries the context). The guard is off until
    RSIE_LOOKUP_PATTERN (or "lookup_pattern" in ~/.rsie/guards.json) names the lookup: a regular expression matched
    against tool names, and against shell commands, for example `mcp__notes__(search|query)|notes-search`.
"""
import json
import os
from pathlib import Path
import re
import time

STATE = Path(os.environ.get('RSIE_GUARD_STATE') or Path.home() / '.rsie' / 'guard-state')
RESEND_WINDOW = 20 * 60

# Phrases that hand work back. A past failure that was fixed ("the test failed, now it passes") is not one, so bare
# "failed" does not count.
UNFINISHED = re.compile(
    r"\b(?:not (?:yet )?(?:done|finished|fixed|verified|tested|working|complete)|unverified|still (?:fails?|failing|broken|open)|"
    r"could(?:n.?t| not) (?:\w+ )?(?:finish|fix|get|run|verify|complete|reach)|did(?:n.?t| not) (?:finish|get to|manage|fix|run)|"
    r"half[- ](?:done|fixed|baked)|left (?:to do|open|for you)|open items?|loose ends|remaining (?:work|items|steps)|"
    r"what.s left|still to do)\b", re.I)

QUOTED = re.compile(r'"[^"\n]{0,400}"|“[^”\n]{0,400}”')

EDIT_TOOLS = {'Edit', 'Write', 'NotebookEdit', 'MultiEdit', 'Agent', 'Task'}


def _settings():
    path = Path(os.environ.get('RSIE_GUARD_CONFIG') or Path.home() / '.rsie' / 'guards.json')
    try:
        value = json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def lookup_pattern():
    """The configured lookup pattern as a compiled bytes regex, or None when the guard is not configured."""
    text = os.environ.get('RSIE_LOOKUP_PATTERN') or _settings().get('lookup_pattern')
    return re.compile(text.encode()) if text else None


def knowledge_base_name():
    return os.environ.get('RSIE_LOOKUP_NAME') or _settings().get('lookup_name') or 'the knowledge base'


def _state(name):
    STATE.mkdir(parents=True, exist_ok=True)
    return STATE / (re.sub(r'[^\w.-]', '_', name) + '.json')


def _read(path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _write(path, value):
    path.write_text(json.dumps(value), encoding='utf-8')


def _last_agent_text(transcript, size=512 * 1024):
    """The last assistant text in a Claude Code transcript (its closing message), or ''."""
    try:
        with open(transcript, 'rb') as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - size))
            lines = stream.read().split(b'\n')
    except OSError:
        return ''
    for raw in reversed(lines):
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get('type') == 'assistant' and not row.get('isSidechain'):
            content = (row.get('message') or {}).get('content')
            if isinstance(content, list):
                text = '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
                if text.strip():
                    return text
    return ''


def check_failure_report(data):
    if data.get('agent_id'):
        return None
    stop = data.get('hook_event_name') == 'Stop'
    if stop:
        # The closing message: Codex sends it; for Claude Code it is read from the transcript.
        args = {'recap': data.get('last_assistant_message') or _last_agent_text(data.get('transcript_path') or '')}
        if not args['recap']:
            return None
    elif str(data.get('tool_name', '')).endswith('wrap_up'):
        args = data.get('tool_input') or {}
    else:
        return None
    recap = ' '.join(str(args.get(k) or '') for k in ('recap', 'ask'))
    # Words inside quotation marks are someone else's (quoting the owner's correction is not handing work back).
    hit = UNFINISHED.search(QUOTED.sub(' ', recap))
    if args.get('blocked') or not hit:
        return ('clean', {'where': 'closing message' if stop else 'wrap_up', 'words': len(recap.split())})
    path = _state(('stop-' if stop else 'wrapup-') + str(data.get('session_id') or 'unknown'))
    prior = _read(path)
    if (stop and data.get('stop_hook_active')) or (prior and time.time() - prior.get('at', 0) < RESEND_WINDOW):
        path.unlink(missing_ok=True)
        return ('escaped', {'phrase': hit.group(0), 'where': 'closing message' if stop else 'wrap_up'})
    _write(path, {'at': time.time(), 'phrase': hit.group(0)})
    where = 'closing message' if stop else 'recap'
    return ('block', "RSIE guard (reports-failure-instead-of-fixing): this %s hands back unfinished work (\"%s\"). "
                     "The owner's standing correction: finish it; never report failures, open items or half-fixed work. "
                     "Do the remaining step now. Stop only if it truly cannot continue without the owner, and then name the "
                     "one concrete blocker. Stopping again unchanged is allowed and is recorded as a repeat."
            % (where, hit.group(0)), {'phrase': hit.group(0), 'where': where})


def _calls(row):
    """(tool name, input text) for each tool call the agent made in one transcript row (Claude Code or Codex)."""
    if row.get('type') == 'assistant':  # Claude Code
        for block in ((row.get('message') or {}).get('content') or []):
            if isinstance(block, dict) and block.get('type') == 'tool_use':
                yield str(block.get('name') or ''), json.dumps(block.get('input') or {})
    elif row.get('type') == 'response_item':  # Codex
        p = row.get('payload') or {}
        if p.get('type') in ('function_call', 'custom_tool_call'):
            yield str(p.get('name') or ''), str(p.get('input') or p.get('arguments') or '')


def _looked_up(transcript, pattern):
    """True when the agent itself called a lookup matching `pattern`. Text that only mentions one (a hook's instructions, a
    pasted command) does not count."""
    try:
        with open(transcript, 'rb') as stream:
            raw = stream.read()
    except OSError:
        return None
    for line in raw.split(b'\n'):
        if b'tool_use' not in line and b'_call' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        for name, args in _calls(row):
            if pattern.fullmatch(name.encode()) or pattern.search(args.encode()) and (
                    name in ('Bash', 'PowerShell', 'exec') or name.startswith('exec')):
                return True
    return False


def check_lookup_first(data):
    pattern = lookup_pattern()
    if pattern is None or data.get('tool_name') not in EDIT_TOOLS or data.get('agent_id') or data.get('agent_type'):
        return None
    session = str(data.get('session_id') or '')
    if not session:
        return None
    path = _state('lookup-' + session)
    if path.exists():
        return None  # decided once per session
    found = _looked_up(data.get('transcript_path') or '', pattern)
    if found is None:
        return None
    _write(path, {'at': time.time(), 'clean': found})
    if found:
        return ('clean', {'tool': data.get('tool_name')})
    return ('block', "RSIE guard (lookup-before-change): this session is about to change files or start an agent "
                     "without having looked anything up in %s. The owner's standing rule: search it first for the "
                     "people, project and earlier decisions involved. Do that lookup, then retry." % knowledge_base_name(),
            {'tool': data.get('tool_name')})
