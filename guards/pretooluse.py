"""Claude Code PreToolUse hook: RSIE mechanical guards for recurring owner corrections.

Each guard looks at one tool call and answers one of:
  None                  the call is not a relevant opportunity for this guard
  ('clean', detail)     a relevant opportunity handled correctly
  ('block', reason, d)  the old mistake; the call is refused with `reason`

Every relevant opportunity is appended to <ledgers>/opportunities.jsonl, so closure can count clean opportunities
and the scorecard can report mistakes per opportunity. The hook fails open: a bug here never stops work.
RSIE_GUARDS_OFF=1 switches every guard off; RSIE_GUARDS_OFF=worktree-outside-project switches off one.
"""
import datetime as dt
import json
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import worktree_guard  # noqa: E402
import closure_guards  # noqa: E402

GUARDS = {
    'worktree-outside-project': worktree_guard.check,
    'reports-failure-instead-of-fixing': closure_guards.check_failure_report,
    'lookup-before-change': closure_guards.check_lookup_first,
}


def ledgers():
    if os.environ.get('RSIE_LEDGERS'):
        return Path(os.environ['RSIE_LEDGERS'])
    pointer = Path.home() / '.rsie' / 'ledger-path.txt'
    if pointer.is_file():
        configured = pointer.read_text(encoding='utf-8-sig').strip()
        if configured:
            return Path(configured)
    return Path.home() / '.rsie' / 'ledgers'


def log(event):
    path = ledgers() / 'opportunities.jsonl'
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'a', encoding='utf-8', newline='\n') as stream:
        stream.write(json.dumps(event, ensure_ascii=False) + '\n')


# Codex names its tools differently; each maps onto the Claude Code tool the guards already understand.
CODEX_TOOLS = {'exec_command': 'Bash', 'shell': 'Bash', 'shell_command': 'Bash', 'local_shell': 'Bash',
               'container.exec': 'Bash', 'apply_patch': 'Edit', 'spawn_agent': 'Agent'}


def normalise(data, agent):
    """One payload shape for both agents: Codex tool names and argument names become Claude Code's."""
    data = dict(data)
    if agent != 'codex':
        return data
    name = str(data.get('tool_name') or '')
    if name in CODEX_TOOLS:
        args = dict(data.get('tool_input') or {})
        command = args.get('command', args.get('cmd'))
        if isinstance(command, list):
            command = ' '.join(str(c) for c in command)
        if command is not None:
            args['command'] = command
        if args.get('workdir') and not data.get('cwd'):
            data['cwd'] = args['workdir']
        data['tool_name'], data['tool_input'] = CODEX_TOOLS[name], args
    return data


def run(data, off=None, agent=None):
    """Return the hook's JSON answer (or None) for one PreToolUse or Stop payload."""
    off = set((os.environ.get('RSIE_GUARDS_OFF') or '').split(',')) if off is None else off
    if '1' in off:
        return None
    agent = agent or os.environ.get('RSIE_AGENT', 'claude')
    data = normalise(data, agent)
    os.environ['RSIE_AGENT'] = agent
    for name, guard in GUARDS.items():
        if name in off:
            continue
        try:
            verdict = guard(data)
        except Exception as exc:  # one broken guard must not stop the others or the work
            verdict = None
            try:
                log({'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'guard': name,
                     'outcome': 'error', 'detail': repr(exc)[:300]})
            except OSError:
                pass
        if not verdict:
            continue
        event = {'at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'guard': name,
                 'outcome': verdict[0], 'agent': os.environ.get('RSIE_AGENT', 'claude'),
                 'session_id': data.get('session_id'), 'tool': data.get('tool_name'),
                 'detail': verdict[-1] if isinstance(verdict[-1], str) else json.dumps(verdict[-1])[:500]}
        try:
            log(event)
        except OSError:
            pass
        if verdict[0] == 'block':
            if data.get('hook_event_name') == 'Stop':
                return {'decision': 'block', 'reason': verdict[1]}
            return {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny',
                                           'permissionDecisionReason': verdict[1]}}
    return None


def main():
    data = json.loads(sys.stdin.buffer.read().decode('utf-8-sig') or '{}')
    agent = sys.argv[sys.argv.index('--agent') + 1] if '--agent' in sys.argv[:-1] else None
    try:  # keys and tool name only, never content: shows which payload shape each host sends
        state = Path(os.environ.get('RSIE_GUARD_STATE') or Path.home() / '.rsie' / 'guard-state')
        sample = state / ('payload-shape-%s.json' % (agent or 'claude'))
        sample.parent.mkdir(parents=True, exist_ok=True)
        sample.write_text(json.dumps({'keys': sorted(data), 'tool_name': data.get('tool_name'),
                                      'event': data.get('hook_event_name'),
                                      'input_keys': sorted(data.get('tool_input') or {}) if isinstance(data.get('tool_input'), dict) else None}),
                          encoding='utf-8')
    except OSError:
        pass
    answer = run(data, agent=agent)
    if answer:
        print(json.dumps(answer))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        sys.exit(0)
