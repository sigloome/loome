"""pre_tool_use hook: block `rm` outside temporary directories; deletions should use `trash`.

Reads the host's hook JSON on stdin and inspects shell (`Bash`) commands only. Each simple command whose program is
`rm` (also `/bin/rm`, after `sudo`/`env`/`nice`/`timeout`/`xargs`/... wrappers) is checked; the strings of
`sh -c`, `eval`, `find -exec` and command substitutions are parsed again:
- every path argument resolves under a temporary directory (/tmp, /private/tmp, /var/folders,
  $TMPDIR unless the command assigns it, <cwd>/local/tmp) -> allowed;
- anything else, including paths built from variables or globs that cannot be resolved -> exit 2
  with a hint to use `trash <path>` (macOS /usr/bin/trash, recoverable from the Trash).
`find ... -delete` and `unlink` outside temp directories are blocked the same way.
The rule lives in the project's agent rules; this hook is only a backstop.
Ported unchanged from the workspace's rm_guard_hook.py, except that a payload without `cwd` falls
back to the process cwd (the hosts start hooks there) instead of a host-specific project variable.
"""
import json
import os
from pathlib import Path
import re
import shlex
import sys

TEMP_ROOTS = ['/tmp', '/private/tmp', '/var/folders', '/private/var/folders']
if os.environ.get('TMPDIR'):
    TEMP_ROOTS.append(os.environ['TMPDIR'])
ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
# Wrapper programs and the options of each that take a separate value.
PREFIXES = {
    'sudo': {'-u', '-g', '-h', '-p', '-C', '-D', '-R', '-T', '-U'},
    'env': {'-u', '-C', '-S'},
    'doas': {'-u', '-C'},
    'stdbuf': {'-i', '-o', '-e'},
    'nice': {'-n'},
    'ionice': {'-c', '-n', '-p'},
    'timeout': {'-s', '-k'},
    'xargs': {'-n', '-I', '-L', '-P', '-s', '-d', '-E', '-a'},
    'command': set(), 'exec': set(), 'nohup': set(), 'time': set(), 'busybox': set(),
}
# Shell keywords and grouping words that may precede a command.
KEYWORDS = {'do', 'then', 'else', 'elif', 'if', 'while', 'until', '{', '!', '('}
# Set per invocation by main(): whether $TMPDIR may be expanded, and extra exempt roots.
EXPAND_TMPDIR = True
EXTRA_ROOTS = []
TMPDIR_ASSIGNED = re.compile(r'\bTMPDIR=|\b(export|declare|typeset|local|readonly)\b[^;&|\n]*\bTMPDIR\b')
SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
SEPARATORS = {';', '&&', '||', '|', '&', '\n', '(', ')'}
SUBSTITUTION = re.compile(r'\$\(([^()]*)\)|`([^`]*)`')
WHOLE_WORD = {'rm', 'unlink', '-delete'}


def split_commands(cmd):
    """Split a shell string into simple commands (word lists); raises ValueError on bad quoting."""
    lex = shlex.shlex(cmd.replace('\n', ' ; '), posix=True, punctuation_chars=';&|()')
    lex.whitespace_split = True
    out, cur = [], []
    for tok in lex:
        if tok in SEPARATORS or set(tok) <= set(';&|()'):
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    return out


def program(words):
    """Strip env assignments and wrapper programs (with their options); return the remaining words."""
    while words and (ASSIGN.match(words[0]) or words[0] in KEYWORDS or os.path.basename(words[0]) in PREFIXES):
        if words[0] in KEYWORDS:
            words = words[1:]
            continue
        value_opts = PREFIXES.get(os.path.basename(words[0]), set())
        is_timeout = os.path.basename(words[0]) == 'timeout'
        words = words[1:]
        while words and words[0].startswith('-') and words[0] != '--':  # wrapper's own options
            takes_value = words[0] in value_opts
            words = words[1:]
            if takes_value:
                words = words[1:]
        if words and words[0] == '--':
            words = words[1:]
        if is_timeout:
            words = words[1:]  # the duration
    return words


def is_temp(path, cwd):
    """True when path is strictly inside a temporary root (the root itself does not count)."""
    for var in ('$TMPDIR', '${TMPDIR}'):
        if path.startswith(var) and EXPAND_TMPDIR and os.environ.get('TMPDIR'):
            path = os.environ['TMPDIR'] + path[len(var):]
    if any(ch in path for ch in '$`*?[{~'):
        return False
    p = Path(os.path.normpath(os.path.join(cwd, path)))
    return any(Path(r) in p.parents for r in (os.path.normpath(x) for x in TEMP_ROOTS + EXTRA_ROOTS))


def find_offending(words, cwd):
    roots = []
    for w in words[1:]:
        if w in ('-H', '-L', '-P') and not roots:
            continue
        if w.startswith('-') or w in ('(', '!', ')'):
            break
        roots.append(w)
    roots = roots or ['.']
    bad_roots = [r for r in roots if not is_temp(r, cwd)]
    bad = bad_roots if '-delete' in words else []
    for i, w in enumerate(words):
        if w in ('-exec', '-execdir', '-ok', '-okdir'):
            sub = []
            for x in words[i + 1:]:
                if x in (';', '+'):
                    break
                sub.append(x)
            found = offending(sub, cwd) or []
            # `{}` stands for the find results, which live under the roots.
            bad += [f for f in found if not f.endswith('{}')] + (bad_roots if any(f.endswith('{}') for f in found) else [])
    return bad


def offending(words, cwd):
    """Return the non-temp targets of a deleting command, or None if it does not delete."""
    words = program(words)
    if not words:
        return None
    name = os.path.basename(words[0])
    if name in ('rm', 'unlink'):
        args, targets, opts_done = words[1:], [], False
        for a in args:
            if not opts_done and a == '--':
                opts_done = True
            elif not opts_done and a.startswith('-') and a != '-':
                continue
            else:
                targets.append(a)
        if not targets:  # e.g. `xargs rm`: targets come from stdin and cannot be checked
            return ['<paths from stdin>']
        return [t for t in targets if not is_temp(t, cwd)]
    if name == 'find':
        return find_offending(words, cwd)
    if name == 'eval':
        return analyze(' '.join(words[1:]), cwd)
    if name in SHELLS:
        for i, a in enumerate(words[1:], 1):
            if not a.startswith('-'):
                break
            if not a.startswith('--') and 'c' in a and i + 1 < len(words):
                return analyze(words[i + 1], cwd)
    return None


def analyze(cmd, cwd, depth=0):
    """Return the blocked targets of every deleting command in a shell string."""
    if depth > 5:
        return ['<nesting too deep>']
    bad = []
    try:
        for words in split_commands(cmd):
            bad += offending(words, cwd) or []
    except ValueError:  # unbalanced quotes: block when a deleting word appears at all
        if any(os.path.basename(w) in WHOLE_WORD for w in re.split(r'[\s;&|()`$]+', cmd)):
            bad.append('<unparseable command>')
    for m in SUBSTITUTION.finditer(cmd):
        bad += analyze(m.group(1) or m.group(2), cwd, depth + 1)
    return bad


def main():
    try:
        data = json.load(sys.stdin)
        if data.get('tool_name') != 'Bash':
            return 0
        cmd = (data.get('tool_input') or {}).get('command')
        # Drop quotes and backslashes first so `r""m` and `r\m` still reach full parsing.
        if not isinstance(cmd, str) or not re.search(r'\b(rm|unlink)\b|-delete\b', re.sub(r'[\\\'"]', '', cmd)):
            return 0
        # Hosts start hooks in the project (or session) directory when the payload has no cwd.
        cwd = data.get('cwd') or os.getcwd()
        global EXPAND_TMPDIR, EXTRA_ROOTS
        EXPAND_TMPDIR = not TMPDIR_ASSIGNED.search(cmd)  # the command may redefine $TMPDIR
        EXTRA_ROOTS = [os.path.join(cwd, 'local', 'tmp')]  # workspace-local agent temp dir
        bad = analyze(cmd, cwd)
    except (ValueError, AttributeError, TypeError):  # malformed input: allow rather than break the session
        return 0
    if not bad:
        return 0
    print('rm-guard: deleting outside temporary directories must use `trash <path>` '
          '(macOS /usr/bin/trash; recoverable from the Trash), not rm / unlink / find -delete. '
          f'Blocked targets: {", ".join(bad)}. Paths built from variables or globs cannot be '
          'checked; write them out, or create a fresh temp dir instead of deleting one '
          '(see AGENTS.md).', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
