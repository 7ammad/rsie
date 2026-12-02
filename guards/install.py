"""Point Claude Code and Codex at one release's guard hook. Idempotent; backs up each file it changes.

  python -I install.py <release-dir> [--python <python.exe>]

Claude Code (~/.claude/settings.json): PreToolUse on shell, edit, agent and wrap_up calls, and Stop (closing message).
Codex (~/.codex/hooks.json): the same two events with --agent codex, appended as new groups so the hooks the owner already
trusted keep their index and trust. Codex asks the owner once to trust a new hook (/hooks, select it, press t);
this script never writes trust itself. It also points ~/.rsie/engine-path.txt at the release and starts each fix's
clean-opportunity count (installed_at in guards/registry.json).
"""
import argparse
import datetime as dt
import json
from pathlib import Path
import shutil

CLAUDE_MATCHER = 'Bash|PowerShell|Edit|Write|NotebookEdit|MultiEdit|Agent|Task|mcp__ccd_turn__wrap_up'
CODEX_MATCHER = 'exec_command|shell|shell_command|local_shell|apply_patch|spawn_agent'
MARK = 'guards/pretooluse.py'
LAUNCHER_NAME = 'guard-hook.py'
# The hosts run this fixed file, which hands over to whichever release ~/.rsie/engine-path.txt names. Its text never
# changes between releases, so a hook the owner trusted once in Codex stays trusted.
LAUNCHER = """\"\"\"RSIE guard hook launcher: runs guards/pretooluse.py from the release named in ~/.rsie/engine-path.txt.\"\"\"
import runpy
import sys
from pathlib import Path

try:
    release = Path((Path.home() / '.rsie' / 'engine-path.txt').read_text(encoding='utf-8-sig').strip())
    script = release / 'guards' / 'pretooluse.py'
    sys.argv[0] = str(script)
    runpy.run_path(str(script), run_name='__main__')
except SystemExit:
    raise
except Exception:
    sys.exit(0)  # fail open: a broken release never stops work
"""


def write_launcher(home=None):
    path = Path(home or Path.home() / '.rsie') / LAUNCHER_NAME
    if not path.is_file() or path.read_text(encoding='utf-8') != LAUNCHER:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(LAUNCHER, encoding='utf-8')
    return path


def backup(path):
    if path.is_file():
        shutil.copy2(path, path.with_name(path.name + '.before-rsie-guards-' + dt.datetime.now().strftime('%Y%m%d%H%M%S')))


def ours(group):
    return any(MARK in c or LAUNCHER_NAME in c
               for c in ((h.get('command') or '').replace('\\', '/') for h in group.get('hooks') or []))


def place(groups, entry):
    """Replace our group in place (keeps its index, so a trusted position stays put) or append it."""
    for index, group in enumerate(groups):
        if ours(group):
            groups[index] = entry
            return
    groups.append(entry)


def install_claude(settings, script, python):
    data = json.loads(settings.read_text(encoding='utf-8')) if settings.is_file() else {}
    hooks = data.setdefault('hooks', {})
    command = '%s -I "%s"' % (python, Path(script).as_posix())
    place(hooks.setdefault('PreToolUse', []), {'matcher': CLAUDE_MATCHER,
                                               'hooks': [{'type': 'command', 'command': command, 'timeout': 10}]})
    place(hooks.setdefault('Stop', []), {'hooks': [{'type': 'command', 'command': command, 'timeout': 10}]})
    backup(settings)
    settings.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def install_codex(hooks_file, script, python):
    data = json.loads(hooks_file.read_text(encoding='utf-8')) if hooks_file.is_file() else {}
    hooks = data.setdefault('hooks', {})
    script = str(script)
    def entry(matcher=None):
        hook = {'type': 'command', 'timeout': 10,
                'command': "'%s' -I '%s' --agent codex" % (python, script),
                'commandWindows': "& '%s' '-I' '%s' '--agent' 'codex'" % (python, script)}
        group = {'hooks': [hook]}
        if matcher:
            group['matcher'] = matcher
        return group
    place(hooks.setdefault('PreToolUse', []), entry(CODEX_MATCHER))
    place(hooks.setdefault('Stop', []), entry())
    backup(hooks_file)
    hooks_file.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('release')
    ap.add_argument('--python', default='python')
    ap.add_argument('--codex-python', help='full path for Codex hooks (default: --python)')
    ap.add_argument('--claude-settings', default=str(Path.home() / '.claude' / 'settings.json'))
    ap.add_argument('--codex-hooks', default=str(Path.home() / '.codex' / 'hooks.json'))
    ap.add_argument('--rsie-home', default=str(Path.home() / '.rsie'))
    ap.add_argument('--skip-claude', action='store_true', help='do not touch Claude Code settings')
    ap.add_argument('--skip-codex', action='store_true', help='do not touch Codex hooks')
    a = ap.parse_args()
    release = Path(a.release).resolve()
    if not (release / 'guards' / 'pretooluse.py').is_file():
        raise SystemExit('no guards/pretooluse.py in ' + str(release))
    launcher = write_launcher(a.rsie_home)
    # The launcher runs whichever release engine-path.txt names; point it at this one.
    (Path(a.rsie_home) / 'engine-path.txt').write_text(str(release), encoding='utf-8')
    stamp_installed(release / 'guards' / 'registry.json')
    if not a.skip_claude:
        install_claude(Path(a.claude_settings), launcher, a.python)
    if not a.skip_codex:
        install_codex(Path(a.codex_hooks), launcher, a.codex_python or a.python)
    print('guards installed from', release)


def stamp_installed(registry, now=None):
    """Start each fix's clean-opportunity count now, unless it already has a start time."""
    data = json.loads(registry.read_text(encoding='utf-8'))
    now = now or dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')
    changed = False
    for fix in data.get('fixes', []):
        if not fix.get('installed_at'):
            fix['installed_at'], changed = now, True
    if changed:
        registry.write_text(json.dumps(data, indent=1) + '\n', encoding='utf-8')
    return data


if __name__ == '__main__':
    main()
