"""pre_tool_use hook: check an agent's `git commit`, `git merge`, and `git push` before they run.

Reads the host's hook JSON on stdin; shell (`Bash`) commands running `git commit`, `git merge`
into a main branch, or `git push` to a main branch are inspected (`cd X && ...`, `git -C X ...`,
subshells, groups, branch switches and env assignments are followed).
For every repository a commit runs in:

1. Gate evidence. The evidence files live in the state root of the active loome install:
   <state root>/requirements/<id>/gate-evidence.json (integration branch) and
   <state root>/requirements/<id>/<direction>/gate-evidence.json (each direction or sub-branch).
   The file whose "branches" lists the current branch is checked by the installed delivery
   workflow's gate checker (`scripts/check_gate.py --evidence <file>`: exit 0 pass, 1 block with
   the reason on stdout). A failing gate blocks (exit 2). Two or more files claiming the branch
   block, since the owner is ambiguous. No matching file: allowed, with a hint except in the
   recorded personal environment repository and its worktrees outside projects. Commits in the
   repository that holds the state root (and, for a repo install, its own repository) are not
   gate-checked, like the workspace's own commits before.
2. Retention (loome_install.retention): in a clone loome restored, a
   staged file whose retention mode is strip or ignore (such as a generated host file) blocks (exit 2).
3. Doc-size budgets (doc_size.py) on the Markdown files the commit takes: a BLOCK overrun blocks.
   This is the commit-time check git's pre-commit hook gives a repo install; a user install has
   no git hook, so the agent-side check carries it.
4. Merge check (pre_push_check.py): when `delivery.pipeline.stages.merge_check` is `enforce`,
   a `git merge` into a main branch or `git push` to a main branch runs `delivery.py checks verify`
   and blocks (exit 2) on failure. Non-blocking at `off`, `observe`, and `suggest`.
5. A `git push` chained with other steps, or inside a shell script in a temporary folder, blocks (exit 2) with
   the rewrite. The host would ask about the
   whole chain and show a parser message instead of the push; alone, the person sees what they approve.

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
import pre_push_check  # noqa: E402
import rm_guard  # noqa: E402
from loome_install import projectcfg, repos  # noqa: E402
from loome_install.common import Scope, resolve_state_root, safe_git, user_scope  # noqa: E402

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


HEREDOC = re.compile(r"""(<<-?[ \t]*\\?(['"]?)([^\s'"\\;&|()<>]{1,64})\2[^\n]*\n)(?:.*?\n)??[ \t]*\3[ \t]*(?=\n|\Z)""", re.S)
PUSH_ALONE = (
    'commit-gate: run the push as its own command, not chained with other steps (and not inside a script, where the '
    'permission rules cannot see it). Separately: write the message with the file tool, '
    '`git -C <abs repo> commit -F <abs file>`, then for a shared branch the owner listed '
    '`python3 -B ~/.loome/core/delivery-workflow/delivery.py branches push --repo <abs repo> --branch <name> '
    '--run <testrun>` (checks the remote and the tests itself, no prompt), otherwise a plain '
    '`git -C <abs repo> push <remote> HEAD:refs/heads/<name>`, which asks. A scratch repository syncs with '
    '`git fetch <path>`.')


MAX_PARSED = 200_000
KEYWORDS = {'if', 'then', 'else', 'elif', 'do', 'while', 'until', '!', 'time'}


def _statements(text):
    """[(words, comes after a pipe)] of a command or script, or None when it cannot be parsed."""
    if text.count('<<') > 100 or len(text) > MAX_PARSED:  # the heredoc pattern is slow on many unclosed ones
        return None
    text = HEREDOC.sub(r'\1', text).replace('\\\n', ' ')
    text = re.sub(r'\d*>&(?:\d+|-)|&>>?', ' ', text)  # `2>&1` is no separator
    lexer = shlex.shlex(text, posix=True, punctuation_chars=';&|()\n')
    lexer.whitespace, lexer.whitespace_split = ' \t\r', True
    parts, part, piped = [], [], False
    try:
        for token in lexer:
            if token and (token in ('{', '}') or set(token) <= set(';&|()\n')):
                parts.append((part, piped))
                part, piped = [], token.strip('\n') in ('|', '|&')
            else:
                part.append(token)
    except ValueError:
        return None
    return parts + [(part, piped)]


def _is_push(words):
    while words and words[0] in KEYWORDS:
        words = words[1:]
    sub, _, rest = git_subcommand(words)
    return sub == 'push' and not {'-n', '--dry-run'} & set(rest)


def push_in_chain(command):
    """Whether a `git push` (not a dry run) shares the command with other steps. `cd` before it and a pipe after
    it do not count. Best effort: what cannot be parsed is left to the host's own question."""
    parts = _statements(command) or []
    pushes = sum(_is_push(words) for words, _ in parts)
    others = sum(bool(words) and words[0] != 'cd' and not piped and not _is_push(words) for words, piped in parts)
    return pushes > 0 and pushes + others > 1


def push_in_temp_script(command, cwd):
    """Whether the command runs a shell script from a temporary folder that pushes: the host's permission rules see
    only `sh <file>`. Scripts of a repository are its own business and are left alone."""
    current, values = Path(cwd), {}
    for words, _ in _statements(command) or []:
        words = [re.sub(r'\$(?:\{(\w+)\}|(\w+))', lambda m: values.get(m[1] or m[2], m[0]), w) for w in words]
        while words and ASSIGN.match(words[0]):
            name, _, value = words.pop(0).partition('=')
            values[name] = value
        if len(words) > 1 and words[0] == 'cd' and words[1] != '-':
            current = current / os.path.expanduser(words[1])
        if not words or os.path.basename(words[0]) not in ('sh', 'bash', 'zsh') or {'-c', '-n'} & set(words):
            continue
        script = next((w for w in words[1:] if not w.startswith('-')), None)
        path = os.path.realpath(current / os.path.expanduser(script)) if script else ''
        if not (any(_under(path, os.path.realpath(root)) for root in rm_guard.TEMP_ROOTS) or '/tmp/agent-' in path):
            continue
        text = _heredoc_for(command, os.path.basename(path))  # written by this very command: newer than the file
        if text is None and os.path.isfile(path) and os.path.getsize(path) <= MAX_PARSED:
            try:
                text = Path(path).read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
        parts = _statements(text or '')
        if parts is None:
            parts = [p for line in text.split('\n') for p in _statements(line) or []]
        if any(_is_push(words) for words, _ in parts) \
                and not git(os.path.dirname(path), 'ls-files', '--', os.path.basename(path)):
            return True
    return False


def _heredoc_for(command, name):
    """The body of the last heredoc this command redirects into a file called `name`, or None."""
    body = None
    for m in HEREDOC.finditer(command):
        line = command[command.rfind('\n', 0, m.start()) + 1:m.end(1)]
        if re.search(r'>\s*["\']?(?:[^\s"\';&|<>]*/)?' + re.escape(name) + r'(?=["\'\s;&|<>]|$)', line):
            body = m[0][len(m[1]):].rpartition('\n')[0]
    return body


def _under(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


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


PUSH_VALUE_OPTS = {'-o', '--push-option', '--receive-pack', '--exec', '--repo', '--recurse-submodules'}
PUSH_SHORT_VALUE = 'o'
MERGE_VALUE_OPTS = {'-s', '--strategy', '-X', '--strategy-option', '-m', '-F', '--file',
                    '--cleanup', '--into-name'}
MERGE_SHORT_VALUE = 'sXmF'
SWITCH_VALUE_OPTS = {'-c', '-C', '--create', '--force-create', '-b', '-B', '--orphan',
                     '--conflict', '--track'}
SWITCH_SHORT_VALUE = 'cCbB'


def _parse_opts(args, value_opts, short_value=''):
    """Return (positionals, {opt: value}) while skipping long, `--opt=val`, and bundled short value flags."""
    pos, vals, skip_key, opts_done = [], {}, None, False
    for a in args:
        if skip_key is not None:
            vals[skip_key] = a
            skip_key = None
        elif opts_done or not a.startswith('-') or a == '-':
            pos.append(a)
        elif a == '--':
            opts_done = True
        elif a.startswith('--') and '=' in a:
            k, v = a.split('=', 1)
            if k in value_opts:
                vals[k] = v
        elif a in value_opts:
            skip_key = a
        elif not a.startswith('--') and len(a) > 2:
            # Bundled short flags: e.g. `-sm "msg"` or `-sours`.
            for idx, ch in enumerate(a[1:], 2):
                if ch in short_value:
                    if idx == len(a):
                        skip_key = f'-{ch}'
                    else:
                        vals[f'-{ch}'] = a[idx:]
                    break
    return pos, vals


def _switch_target(sub, args):
    """Best-effort target branch of `git checkout <branch>` or `git switch <branch>`."""
    if '--' in args:
        return None  # pathspec checkout
    pos, vals = _parse_opts(args, SWITCH_VALUE_OPTS, SWITCH_SHORT_VALUE)
    for k in ('-c', '-C', '--create', '--force-create', '-b', '-B', '--orphan'):
        if k in vals:
            return vals[k]
    return pos[0] if pos else None


def merge_push_ops(command, cwd):
    """Yield (subcommand, directory, args, switched_branch_or_none) for each `git merge`/`git push`."""
    current = Path(cwd)
    switched: dict[Path, str] = {}
    for words in segments(command):
        if len(words) >= 2 and words[0] == 'cd' and words[1] != '-':
            current = (current / Path(words[1]).expanduser()).resolve()
            continue
        sub, cdir, rest = git_subcommand(words)
        target = (current / Path(cdir).expanduser()).resolve() if cdir else current
        if sub in ('checkout', 'switch'):
            br = _switch_target(sub, rest)
            if br:
                switched[target] = br
        elif sub in ('merge', 'push'):
            yield sub, target, rest, switched.get(target)


def _merge_check_block(op, target, args, evidence_root, switched_branch=None):
    """Return a blocking message if `op` targets a main branch and `checks verify` fails under enforce, else ''."""
    top_str = git(target, 'rev-parse', '--show-toplevel')
    if not top_str:
        return ''
    repo_root = Path(top_str).resolve()
    proj_root, cfg_path, repo_name = pre_push_check.resolve_project_and_repo(repo_root, install_root=INSTALL_ROOT)
    if cfg_path is None or not pre_push_check.merge_check_is_enforced(cfg_path):
        return ''

    def lookup_evidence(branch_name):
        if not branch_name:
            return None
        ev = pre_push_check.find_evidence_for_branch(branch_name, proj_root, cfg_path, install_root=INSTALL_ROOT)
        if ev is not None:
            return ev
        matches = evidence_for(evidence_root, branch_name) if evidence_root.is_dir() else []
        return matches[0] if len(matches) == 1 else None

    if op == 'merge':
        if any(f in args for f in ('--abort', '--continue', '--quit')):
            return ''
        mains = pre_push_check.main_branches(repo_root)
        cur_branch = git(repo_root, 'symbolic-ref', '--short', '-q', 'HEAD')
        eff_branch = switched_branch or cur_branch
        if eff_branch not in mains:
            return ''
        pos, _ = _parse_opts(args, MERGE_VALUE_OPTS, MERGE_SHORT_VALUE)
        if not pos:
            return ''
        diff_base = eff_branch if (switched_branch and git(repo_root, 'rev-parse', '--verify', '-q', eff_branch)) else 'HEAD'
        for src in pos:
            if not src or src.startswith('-'):
                continue
            src_sha = git(repo_root, 'rev-parse', '--verify', '-q', f'{src}^{{commit}}')
            if not src_sha:
                continue
            ev = lookup_evidence(src.removeprefix('refs/heads/'))
            ok, msg = pre_push_check.run_checks_verify(
                cfg_path, repo_name, repo_root, diff_base=diff_base, head_ref=src_sha, evidence=ev,
            )
            if ok is False:
                return f'commit-gate: {repo_root} ({eff_branch} <- {src}): merge check blocked merge: {msg}'
        return ''

    if op == 'push':
        if any(f in args for f in ('-d', '--delete', '-n', '--dry-run')):
            return ''
        pos, vals = _parse_opts(args, PUSH_VALUE_OPTS, PUSH_SHORT_VALUE)
        cur_branch = git(repo_root, 'symbolic-ref', '--short', '-q', 'HEAD')
        eff_branch = switched_branch or cur_branch
        explicit_repo = vals.get('--repo')
        if explicit_repo:
            remote = explicit_repo
            refspecs = list(pos)
        elif pos:
            remote = pos[0]
            refspecs = pos[1:]
        else:
            tracked_remote = git(repo_root, 'config', '--get', f'branch.{eff_branch}.remote') if eff_branch else ''
            remote = tracked_remote or 'origin'
            refspecs = []

        mains = pre_push_check.main_branches(repo_root, remote=remote)
        push_all = any(f in args for f in ('--all', '--mirror'))
        targets: list[tuple[str, str]] = []
        if push_all:
            for m in sorted(mains):
                if git(repo_root, 'rev-parse', '--verify', '-q', f'refs/heads/{m}'):
                    targets.append((m, m))
        elif not refspecs:
            if eff_branch in mains:
                targets.append((eff_branch if switched_branch else 'HEAD', eff_branch))
            elif eff_branch:
                # Check if feature branch tracks a main branch upstream.
                up = git(repo_root, 'rev-parse', '--abbrev-ref', '--symbolic-full-name', f'{eff_branch}@{{upstream}}')
                if up and '/' in up:
                    up_remote, up_branch = up.split('/', 1)
                    if up_branch in pre_push_check.main_branches(repo_root, remote=up_remote):
                        remote = up_remote
                        targets.append((eff_branch if switched_branch else 'HEAD', up_branch))
        else:
            for spec in refspecs:
                cleaned = spec.lstrip('+')
                if ':' in cleaned:
                    src, dst = cleaned.split(':', 1)
                    if not src:
                        continue  # ref deletion `:branch`
                    if src in ('HEAD', '@') and switched_branch:
                        src = switched_branch
                    dst_branch = dst.removeprefix('refs/heads/')
                    if dst_branch in mains:
                        targets.append((src, dst_branch))
                else:
                    if cleaned in ('HEAD', '@'):
                        src = eff_branch if switched_branch else 'HEAD'
                        dst_branch = eff_branch
                    else:
                        src = cleaned
                        dst_branch = cleaned.removeprefix('refs/heads/')
                    if dst_branch in mains:
                        targets.append((src, dst_branch))

        for src_ref, dst_branch in targets:
            if not src_ref or src_ref.startswith('-'):
                continue
            src_sha = git(repo_root, 'rev-parse', '--verify', '-q', f'{src_ref}^{{commit}}')
            if not src_sha:
                continue
            base = None
            for cand in (f'{remote}/{dst_branch}', f'origin/{dst_branch}', f'{src_sha}~1'):
                if git(repo_root, 'rev-parse', '--verify', '-q', cand):
                    base = cand
                    break
            if not base:
                continue
            ev_name = eff_branch if src_ref in ('HEAD', '@') else src_ref.removeprefix('refs/heads/')
            ev = lookup_evidence(ev_name) or lookup_evidence(dst_branch)
            ok, msg = pre_push_check.run_checks_verify(
                cfg_path, repo_name, repo_root, diff_base=base, head_ref=src_sha, evidence=ev,
            )
            if ok is False:
                return f'commit-gate: {repo_root}: merge check blocked push to {remote}/{dst_branch}: {msg}'
    return ''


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


def is_person_repo(target, common):
    """Only suppress the no-evidence hint for a known personal checkout or its worktrees."""
    try:
        install = user_scope().root
        raw = projectcfg.environment(install).get('person_dir')
        if not isinstance(raw, str) or not Path(raw).is_absolute():
            return False
        person = Path(raw)
        # A person layer can be a subdirectory. Never silence its enclosing repository.
        if projectcfg.common_dir(person) != common or not repos.is_repo_root(person):
            return False
        top = projectcfg.toplevel(target)
        if top is None:
            return False

        def is_primary(root):
            result = safe_git(root, 'rev-parse', '--absolute-git-dir', check=False)
            return result.returncode == 0 and result.stdout.strip() == str(common)

        roots = {person.resolve(), top}
        if common.name != '.git' and not any(is_primary(root) for root in roots):
            # A separate Git directory gives linked worktrees no path back to the primary.
            return False
        projects = repos.load(install, strict=True)
        registered = set(projects)
        for members in projects.values():
            registered.update(members)
        if common.name == '.git' and common.parent not in roots:
            # A separate Git directory can itself be named .git. Check Git's primary
            # worktree and index, and any registered gitfile pointing to the same directory.
            primary = projectcfg.toplevel(common.parent)
            if primary is None or not is_primary(primary):
                return False
            indexed = safe_git(primary, 'ls-files', '--', projectcfg.LEGACY_REL.as_posix(),
                               f':(glob){projectcfg.CENTRAL_BASE.as_posix()}/*/config/**', check=False)
            if indexed.returncode or indexed.stdout:
                return False
            if any(root.is_absolute() and (root / '.git').is_file() and is_primary(root)
                   for root in map(Path, registered)):
                return False
            roots.add(primary)
        return not any(str(root) in registered or projectcfg.has_config(root, install) for root in roots)
    except (OSError, ValueError, RecursionError):
        return False  # Unreadable or deeply nested metadata must not interrupt later checks.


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


def run_checker(checker, evidence, root=None):
    """(ok, or None when the checker itself failed, message).

    Exit 1 is a verdict only without a traceback: a checker that crashes (e.g. a missing
    import) must not block every commit on the branch. It runs in the hook's own working directory and is
    given the commit's repository as `--root` and `--commit-time`. A checker from before those arguments
    may exit non-zero without a verdict (a verdict is exit 1 with a BLOCK line): it is run again without
    them, so its result is what it was.
    """
    def call(*extra):
        env = {**os.environ, 'LOOME_RECORDS_SYNC': '0'}
        return subprocess.run([sys.executable, str(checker), '--evidence', str(evidence), *extra],
                              capture_output=True, text=True, env=env)
    proc = call('--commit-time', *(('--root', str(root)) if root else ()))
    if proc.returncode not in (0, 1) or (proc.returncode == 1 and 'BLOCK' not in proc.stdout + proc.stderr):
        proc = call()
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
        from loome_install.common import repo_root
        root = repo_root(target)
        found = restore.retention_problems(INSTALL_ROOT, user_scope(), root)
    except Exception:  # noqa: BLE001 - a broken check must not block every commit
        return ''
    from loome_install import retention
    return '\n'.join(retention.blocking(found or []))


def decide(command, cwd):
    """Return (exit_code, message)."""
    if re.search(r'\b(?:sh|bash|zsh)\s', command) and push_in_temp_script(command, cwd):
        return 2, PUSH_ALONE
    if not any(kw in command for kw in ('commit', 'merge', 'push')):
        return 0, ''
    targets = list(commit_dirs(command, cwd)) if 'commit' in command else []
    mp_ops = list(merge_push_ops(command, cwd)) if ('merge' in command or 'push' in command) else []
    if not targets and not mp_ops:
        return (2, PUSH_ALONE) if 'push' in command and push_in_chain(command) else (0, '')
    scope, root = state_root()
    evidence_root = root / 'requirements'
    exempt = exempt_dirs(scope, root)
    notes = []
    for op, target, args, switched_branch in mp_ops:
        report = _merge_check_block(op, target, args, evidence_root, switched_branch=switched_branch)
        if report:
            return 2, report
    if 'push' in command and push_in_chain(command):
        return 2, PUSH_ALONE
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
            if is_person_repo(target, common):
                continue
            label = 'detached HEAD' if branch in ('', 'HEAD') else f'branch {branch!r}'
            notes.append(f'commit-gate: no gate-evidence.json lists {label}; allowed. '
                         'If this belongs to a requirement, add the branch to the gate-evidence.json of its direction or integration branch.')
            continue
        checker = gate_checker()
        if checker is None:
            notes.append(f'commit-gate: {evidence.relative_to(root)} lists {branch!r}, but no gate checker '
                         '(scripts/check_gate.py of the delivery workflow skill) is installed; allowed.')
            continue
        ok, message = run_checker(checker, evidence, root=target)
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
    import hook_timing

    sys.exit(hook_timing.run("commit_gate", main))
