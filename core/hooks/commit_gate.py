"""pre_tool_use hook: check an agent's `git commit` before it runs.

Reads the host's hook JSON on stdin; only shell (`Bash`) commands that run `git commit` are inspected
(`cd X && git commit`, `git -C X commit`, subshells, groups and env assignments are followed).
For every repository a commit runs in:

1. Gate evidence. The evidence files live in the state root of the active loome install:
   <state root>/requirements/<id>/gate-evidence.json (integration branch) and
   <state root>/requirements/<id>/<direction>/gate-evidence.json (each direction or sub-branch).
   The file whose "branches" lists the current branch is checked by the installed delivery
   workflow's gate checker (`scripts/check_gate.py --evidence <file>`: exit 0 pass, 1 block with
   the reason on stdout). A failing gate blocks (exit 2). Two or more files claiming the branch
   block, since the owner is ambiguous. No matching file: allowed, with a hint. Commits in the
   repository that holds the state root (and, for a repo install, its own repository) are not
   gate-checked, like the workspace's own commits before.
2. Retention (loome_install.retention): in a clone loome restored, a
   staged file whose retention mode is strip or ignore (such as a generated host file) blocks (exit 2).
3. Doc-size budgets (doc_size.py) on the Markdown files the commit takes: a BLOCK overrun blocks.
   This is the commit-time check git's pre-commit hook gives a repo install; a user install has
   no git hook, so the agent-side check carries it.

Ported from the workspace's commit_gate_hook.py; the rules live in the delivery workflow and
the documentation guide, and this hook is only a backstop. Malformed input is allowed (exit 0).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL_ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(INSTALL_ROOT / 'install'))
import doc_size  # noqa: E402
from loome_install.common import Scope, resolve_state_root  # noqa: E402

CHECKER_GLOBS = ("*/skills/*/scripts/check_gate.py", "*/*/skills/*/scripts/check_gate.py")


def git(cwd, *args):
    out = subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else ''


ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
OPTS_WITH_VALUE = {'-C', '-c', '--git-dir', '--work-tree', '--namespace'}


def git_subcommand(words):
    """Return (subcommand, -C dir, rest) for a `git ...` word list, skipping env assignments and global options."""
    while words and ASSIGN.match(words[0]):
        words = words[1:]
    if words[:1] != ['git']:
        return None, None, []
    i, cdir = 1, None
    while i < len(words) and words[i].startswith('-'):
        if words[i] in OPTS_WITH_VALUE:
            if words[i] == '-C' and i + 1 < len(words):
                cdir = words[i + 1]
            i += 2
        else:
            i += 1
    return (words[i] if i < len(words) else None), cdir, words[i + 1:]


def segments(command):
    """Split a shell command on unquoted &&, ||, ;, | and subshell/group brackets into word lists."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|(){}')
    lexer.whitespace_split = True
    part = []
    try:
        for token in lexer:
            if token and set(token) <= set(';&|(){}'):
                yield part
                part = []
            else:
                part.append(token)
    except ValueError:
        pass
    yield part


def commit_dirs(command, cwd):
    """Yield (directory, commit args) for each `git commit` in the command."""
    current = Path(cwd)
    for words in segments(command):
        if len(words) >= 2 and words[0] == 'cd' and words[1] != '-':
            current = (current / Path(words[1]).expanduser()).resolve()
            continue
        sub, cdir, rest = git_subcommand(words)
        if sub == 'commit':
            yield ((current / Path(cdir).expanduser()).resolve() if cdir else current), rest


# `git commit` options that take the next word as their value.
COMMIT_VALUE_OPTS = {'-m', '-F', '-C', '-c', '-t', '--message', '--file', '--reuse-message',
                     '--reedit-message', '--template', '--author', '--date', '--cleanup',
                     '--fixup', '--squash', '--trailer', '--pathspec-from-file'}


def commit_takes(args):
    """(stages tracked changes itself: -a / --all, pathspecs, -i / --include) of a commit."""
    everything, include, paths, skip, opts_done = False, False, [], False, False
    for a in args:
        if skip:
            skip = False
        elif opts_done or not a.startswith('-') or a == '-':
            paths.append(a)
        elif a == '--':
            opts_done = True
        elif a in COMMIT_VALUE_OPTS:
            skip = True
        elif a == '--all':
            everything = True
        elif a == '--include':
            include = True
        elif not a.startswith('--'):
            # Bundled short flags: the first flag that takes a value ends the bundle.
            for i, ch in enumerate(a[1:], 2):
                if ch == 'a':
                    everything = True
                elif ch == 'i':
                    include = True
                if ch in 'mFCct':
                    skip = i == len(a)  # `-am msg`: the value is the next word
                    break
    return everything, paths, include


# --- install context ----------------------------------------------------------


def install_scope():
    """The Scope of the install this hook belongs to (user: ~/.loome, repo: <repo>/.loome)."""
    host = INSTALL_ROOT.parent
    home = Path(os.path.expanduser('~')).resolve()
    return Scope('user' if host == home else 'repo', host, INSTALL_ROOT)


def state_root():
    scope = install_scope()
    return scope, resolve_state_root(scope)[0]


def common_dir(path):
    out = git(path, 'rev-parse', '--path-format=absolute', '--git-common-dir')
    return Path(out).resolve() if out else None


def exempt_dirs(scope, root):
    """Git common dirs whose commits skip the gate: the repo holding the state root, and a repo install's own repo."""
    out = set()
    probe = root
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    for path in (probe, scope.host if scope.kind == 'repo' else None):
        if path is not None and (d := common_dir(path)):
            out.add(d)
    return out


def evidence_for(evidence_root, branch):
    """Return every evidence file whose "branches" lists `branch`."""
    found = []
    # Documented layout only: <id>/gate-evidence.json and <id>/<direction>/gate-evidence.json.
    for f in sorted([*evidence_root.glob('*/gate-evidence.json'), *evidence_root.glob('*/*/gate-evidence.json')]):
        try:
            data = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and branch in (data.get('branches') or []):
            found.append(f)
    return found


def gate_checker():
    found = sorted({p for g in CHECKER_GLOBS for p in INSTALL_ROOT.glob(g)})
    return found[0] if found else None


def run_checker(checker, evidence):
    """(ok, or None when the checker itself failed, message).

    Exit 1 is a verdict only without a traceback: a checker that crashes (e.g. a missing
    import) must not block every commit on the branch.
    """
    proc = subprocess.run([sys.executable, str(checker), '--evidence', str(evidence)],
                          capture_output=True, text=True)
    message = (proc.stdout.strip() or proc.stderr.strip()).splitlines()
    message = message[-1] if message else ''
    if proc.returncode == 0:
        return True, message
    if proc.returncode == 1 and 'Traceback (most recent call last)' not in proc.stderr:
        return False, message
    return None, message


def path_md(target, root, paths):
    """Repo-relative *.md files a pathspec commit takes from the working tree."""
    for args in (('diff', 'HEAD', '--name-only', '--diff-filter=AMR'), ('ls-files', '--full-name')):
        proc = doc_size.git(target, *args, '--', *paths)
        if proc.returncode == 0:
            names = proc.stdout.decode('utf-8', 'replace').splitlines()
            return {n for n in names if n.endswith('.md')}
    return set()


def doc_size_block(target, args=()):
    """The doc-size report when the commit would take a file over a BLOCK budget, else ''."""
    root = doc_size.repo_root(target)
    config = doc_size.find_config(root, None) if root else None
    if config is None:
        return ''
    everything, paths, include = commit_takes(list(args))
    rules = doc_size.parse_rules(config.read_text(encoding='utf-8'))
    staged = set(doc_size.staged_md(root))
    if paths:
        worktree = path_md(target, root, paths)
        files = (staged | worktree) if include else worktree
    elif everything:
        worktree = set(doc_size.git_md_files(root, 'diff', '--name-only', '--diff-filter=AMR'))
        files = staged | worktree
    else:
        worktree, files = set(), staged

    def read(rel):
        if rel in worktree:
            path = root / rel
            return path.read_bytes() if path.is_file() else b''
        proc = doc_size.git(root, 'show', f':{rel}')
        return proc.stdout if proc.returncode == 0 else b''
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        status = doc_size.check_files(root, rules, sorted(files), staged=True, read=read)
    return err.getvalue().strip() if status else ''


def retention_block(target):
    """The retention problems that should stop a commit in `target`, as text ('' when none or not managed).

    Only "is staged/committed but its mode is ..." and "still contains loome content" items block;
    a missing pointer is for doctor to report (fixable with `retention apply`). Any failure to run
    the check allows the commit, like the other checks of this backstop.
    """
    try:
        from loome_install import restore  # imported late: it loads the adapters
        from loome_install.common import repo_root, user_scope
        root = repo_root(target)
        found = restore.retention_problems(INSTALL_ROOT, user_scope(), root)
    except Exception:  # noqa: BLE001 - a broken check must not block every commit
        return ''
    blocking = [p for p in found or [] if ' is staged but its mode is ' in p or 'still contains loome content' in p]
    return '\n'.join(blocking)


def decide(command, cwd):
    """Return (exit_code, message)."""
    if 'commit' not in command:
        return 0, ''
    targets = list(commit_dirs(command, cwd))
    if not targets:
        return 0, ''
    scope, root = state_root()
    evidence_root = root / 'requirements'
    exempt = exempt_dirs(scope, root)
    notes = []
    for target, args in targets:
        report = doc_size_block(target, args)
        if report:
            return 2, (f'commit-gate: {target}: {report}\n'
                       'Split the BLOCK files per the documentation guide, then retry.')
        report = retention_block(target)
        if report:
            return 2, (f'commit-gate: {target}: retention check failed:\n{report}\n'
                       'Unstage these files (git restore --staged <file>), then retry.')
        common = common_dir(target)
        if not common or common in exempt:
            continue
        branch = git(target, 'symbolic-ref', '--short', '-q', 'HEAD') or git(target, 'rev-parse', '--abbrev-ref', 'HEAD')
        matches = evidence_for(evidence_root, branch)
        if len(matches) > 1:
            files = ', '.join(str(f.relative_to(root)) for f in matches)
            return 2, (f'commit-gate: branch {branch!r} is claimed by several evidence files ({files}). '
                       'Each branch must belong to exactly one file: give each direction its own sub-branch.')
        evidence = matches[0] if matches else None
        if not evidence:
            label = 'detached HEAD' if branch in ('', 'HEAD') else f'branch {branch!r}'
            notes.append(f'commit-gate: no gate-evidence.json lists {label}; allowed. '
                         'If this belongs to a requirement, add the branch to the gate-evidence.json of its direction or integration branch.')
            continue
        checker = gate_checker()
        if checker is None:
            notes.append(f'commit-gate: {evidence.relative_to(root)} lists {branch!r}, but no gate checker '
                         '(scripts/check_gate.py of the delivery workflow skill) is installed; allowed.')
            continue
        ok, message = run_checker(checker, evidence)
        if ok is None:
            notes.append(f'commit-gate: the gate checker failed on {evidence.relative_to(root)} ({message}); allowed.')
        elif not ok:
            return 2, (f'commit-gate: {target} ({branch}) blocked by {evidence.relative_to(root)}: {message}. '
                       'Fill the missing evidence (see the development workflow stages), then retry.')
    return 0, '\n'.join(notes)


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get('tool_name') != 'Bash':
        return 0
    command = (payload.get('tool_input') or {}).get('command', '')
    if not isinstance(command, str):
        return 0
    code, message = decide(command, payload.get('cwd') or os.getcwd())
    if code == 2:
        print(message, file=sys.stderr)
    elif message:
        print(json.dumps({'systemMessage': message}))
    return code


if __name__ == '__main__':
    sys.exit(main())
