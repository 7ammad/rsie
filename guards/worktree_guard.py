"""Guard: `git worktree add` must target <repo>/.worktrees/, never a sibling folder beside the project.

The rule was given to the agents as text, broken the same day, and kept being broken until this guard went in.

Claude Code's own worktree folder, <repo>/.claude/worktrees/, is inside the project and also allowed.
"""
import os
from pathlib import Path
import re
import shlex
import subprocess

TOOLS = {'Bash', 'PowerShell'}
SEPARATORS = re.compile(r'&&|\|\||;|\||\n')
VALUE_OPTIONS = {'-b', '-B', '--reason', '--orphan'}
ALLOWED = ('.worktrees', str(Path('.claude') / 'worktrees'))
REASON = ("RSIE guard (worktree-outside-project): the owner's rule is that every worktree goes inside its project "
          "folder, at <repo>/.worktrees/<name>, never as a sibling folder beside it. This command would create {target}. "
          "Run it again with the path {suggest}.")


# Outside a readable repository, a new folder directly inside one of these is the sibling-folder mistake.
DEV_NAMES = {n.strip().lower() for n in (os.environ.get('RSIE_DEV_FOLDERS') or 'dev,src,code,projects,repos').split(',')
             if n.strip()}

HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?^\s*\2\s*$", re.S | re.M)


def _words(segment):
    """Shell words of one segment; [] when it does not parse (then it is text inside a string, not a command)."""
    try:
        return shlex.split(segment.replace('\\', '/'), posix=True)
    except ValueError:
        return []


VARIABLE = re.compile(r'\$\{(\w+)\}|\$env:(\w+)|\$(\w+)|%(\w+)%', re.I)
ASSIGN = re.compile(r'^(?:export\s+|set\s+)?\$?(\w+)\s*=\s*(.+)$', re.I)


def _expand(word, names):
    """The word with shell variables filled in, or None when one cannot be known before the command runs."""
    if word is None:
        return None
    missing = []

    def fill(match):
        name = next(g for g in match.groups() if g)
        for key in (name, name.upper()):
            if names.get(key) is not None:
                return names[key]
        missing.append(name)
        return match.group(0)

    out = VARIABLE.sub(fill, word)
    return None if missing or '$(' in out or '`' in out else out


def _resolve(path, base):
    if path is None or base is None:
        return None
    p = Path(path.strip('"\''))
    return (p if p.is_absolute() else Path(base) / p).resolve()


def repo_root(directory):
    """The main checkout of the repository that contains `directory` (worktrees resolve to their main repo)."""
    try:
        done = subprocess.run(['git', '-C', str(directory), 'rev-parse', '--path-format=absolute', '--git-common-dir'],
                              capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    common = done.stdout.strip()
    if done.returncode or not common:
        return None
    return Path(common).resolve().parent


def worktree_adds(command, cwd):
    """(directory git runs in, target path) for each `git worktree add` in a shell command line."""
    here = Path(cwd or '.')
    names = dict(os.environ)
    found = []
    command = HEREDOC.sub(' ', command)  # a heredoc body is data for another program, not shell commands
    for segment in SEPARATORS.split(command):
        segment = segment.strip()
        assigned = ASSIGN.match(segment)
        if assigned and ' ' not in assigned.group(2).strip().strip('"\''):
            value = _words(assigned.group(2))
            names[assigned.group(1)] = _expand(value[0], names) if value else ''
            continue
        words = _words(segment)
        while words and re.match(r'^\w+=', words[0]):  # VAR=value git ... (bash prefix assignment)
            key, _, value = words.pop(0).partition('=')
            names[key] = _expand(value, names)
        if not words:
            continue
        if words[0].lower() in ('cd', 'set-location', 'pushd', 'sl') and len(words) > 1:
            here = _resolve(_expand(words[-1], names), here)
            continue
        if Path(words[0]).name.lower() not in ('git', 'git.exe'):
            continue
        rest, where = words[1:], here
        while rest and rest[0] in ('-C', '-c'):
            if rest[0] == '-C' and len(rest) > 1:
                where = _resolve(_expand(rest[1], names), where)
            rest = rest[2:]
        if rest[:2] != ['worktree', 'add']:
            continue
        args, skip = rest[2:], False
        for word in args:
            if skip:
                skip = False
                continue
            if word in VALUE_OPTIONS:
                skip = True
                continue
            if word.startswith('-'):
                continue
            found.append((where, _resolve(_expand(word, names), where)))
            break
    return found


def allowed(root, target):
    for folder in ALLOWED:
        base = (root / folder).resolve()
        if target != base and base in target.parents:
            return True
    return False


def check(data):
    if data.get('tool_name') not in TOOLS:
        return None
    command = (data.get('tool_input') or {}).get('command') or ''
    if 'worktree' not in command:
        return None
    adds = worktree_adds(command, data.get('cwd'))
    if not adds:
        return None
    if any(where is None or target is None for where, target in adds):
        # A path built from a variable or command output cannot be judged before it runs: not counted either way.
        return ('unknown', {'command': command[:300]})
    for where, target in adds:
        root = repo_root(where)
        if root is None:
            # Not inside a repository we can read: refuse only the known bad shape, a new folder beside a project.
            if target.parent.name.lower() in DEV_NAMES:
                return ('block', REASON.format(target=target, suggest='<project>/.worktrees/' + target.name),
                        {'target': str(target), 'root': None})
            continue
        if not allowed(root, target):
            suggest = (root / '.worktrees' / target.name).as_posix()
            return ('block', REASON.format(target=target.as_posix(), suggest=suggest),
                    {'target': str(target), 'root': str(root)})
    return ('clean', {'targets': [str(t) for _, t in adds]})


def audit(dev_root):
    """Worktrees in dev_root that sit outside their own project folder: mistakes that got past the guard.

    Folders a tool manages elsewhere (the Codex app's ~/.codex/worktrees) and folders inside the project are not the
    sprawl the rule is about, so they are not counted here; the hook still steers new ones to .worktrees/.
    """
    dev = Path(dev_root).resolve()
    escaped = []
    for repo in sorted(Path(dev_root).iterdir()):
        if not (repo / '.git').is_dir():
            continue
        try:
            done = subprocess.run(['git', '-C', str(repo), 'worktree', 'list', '--porcelain'],
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            continue
        root = repo.resolve()
        for line in done.stdout.splitlines():
            if not line.startswith('worktree '):
                continue
            path = Path(line[9:]).resolve()
            if path == root or root in path.parents or dev not in path.parents:
                continue
            created = None
            try:
                created = path.stat().st_ctime if path.exists() else None
            except OSError:
                pass
            escaped.append({'repo': str(root), 'worktree': str(path), 'created': created})
    return escaped
