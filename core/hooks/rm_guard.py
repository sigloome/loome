"""pre_tool_use hook: block `rm` outside temporary directories; deletions should use `trash`.

Reads the host's hook JSON on stdin and inspects shell (`Bash`) commands only. Each simple command whose program is
`rm` (also `/bin/rm`, after `sudo`/`env`/`nice`/`timeout`/`xargs`/... wrappers) is checked; the strings of
`sh -c`, `eval`, `find -exec` and command substitutions are parsed again. Comments and here-document
bodies are skipped and scanning resumes after the terminator; a body is still parsed as commands
unless every command on its line is a known data reader (DATA_READER) and the `<<` is neither piped on
nor inside an open `(` or backtick, and its `$(...)` when the delimiter is unquoted. A script written by a
here-document and run later (`cat <<EOF >s.sh; bash s.sh`) is not inspected. An unterminated
here-document blocks when rm / unlink / -delete appears anywhere. A path argument is then judged:
- every path argument resolves under a temporary directory (/tmp, /private/tmp, /var/folders,
  $TMPDIR unless the command assigns it, <cwd>/local/tmp, <state-root>/tmp/agent-*) -> allowed;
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
AGENT_BASE = ''  # `<state-root>/tmp`; only its `agent-*` folders are exempt
INSTALL_ROOT = Path(__file__).resolve().parents[2]  # <install>/core/hooks/<this file>
CWD_CHANGE = re.compile(r'\b(cd|pushd|popd|chdir)\b')
TMPDIR_ASSIGNED = re.compile(r'\bTMPDIR=|\b(export|declare|typeset|local|readonly)\b[^;&|\n]*\bTMPDIR\b')
SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh'}
SEPARATORS = {';', '&&', '||', '|', '&', '\n', '(', ')'}
SUBSTITUTION = re.compile(r'\$\(([^()]*)\)|`([^`]*)`')
WHOLE_WORD = {'rm', 'unlink', '-delete'}
# Programs whose here-document body is data, not shell commands (`python3 - <<EOF`, `git commit -F -`).
DATA_READER = re.compile(r'^(python[0-9.]*|node|ruby|perl|cat|tee|git|gh|glab|jq|yq|grep|head|tail|'
                         r'wc|sort|uniq|tr|cut|diff|patch|curl)$')
# Readers that would run inline code (`perl -ne 'system $_'`, `git -c alias.x='!sh'`): data only
# when no option is given apart from a lone `-` for stdin.
OPTION_SENSITIVE = re.compile(r'^(python[0-9.]*|node|ruby|perl|git)$')


def deleting_word(text):
    """True when a whole-word rm / unlink / -delete appears anywhere (quotes and backslashes ignored)."""
    text = re.sub(r'[\\\'"]', '', text)
    return any(os.path.basename(w) in WHOLE_WORD for w in re.split(r'[\s;&|()`$<>]+', text))


def feeds_shell(line, nested):
    """True unless the body is plainly data: not inside an open `(`/backtick (`nested`), not piped on,
    and every command on the line is a known data reader (anything else may run it as a script)."""
    if nested or line.rstrip().endswith(('|', '|&')):
        return True
    try:
        commands = split_commands(line)
    except ValueError:
        return True
    for words in commands:
        words = program(words)
        name = os.path.basename(words[0]) if words else ''
        if not DATA_READER.match(name):
            return True
        if OPTION_SENSITIVE.match(name):
            # git subcommand options (`commit -F -`) are fine; only options before the subcommand count.
            args = words[1:]
            while name == 'git' and args[:1] == ['-C'] and len(args) > 1:  # `git -C <dir>` stays data
                args = args[2:]
            opts = args[:1] if name == 'git' else args
            if any(a.startswith('-') and a != '-' for a in opts):
                return True
    return False


def strip_heredocs(cmd):
    """Remove comments and here-document bodies; join lines with ` ; ` outside quotes.

    Returns (text, bodies, terminated): `text` is the command with bodies removed, `bodies` a list of
    (body, delimiter_quoted, feeds_shell) and `terminated` False when a here-document never ends.
    """
    out, bodies, pending, line_start = [], [], [], 0
    i, n, quote = 0, len(cmd), None
    while i < n:
        c = cmd[i]
        if quote == "'":
            quote = None if c == "'" else quote
            out.append(c)
            i += 1
            continue
        if c == '\\' and i + 1 < n:
            if cmd[i + 1] != '\n':  # a backslash-newline is a line continuation: drop both
                out.append(cmd[i:i + 2])
            i += 2
            continue
        if quote == '"':
            quote = None if c == '"' else quote
            out.append(c)
            i += 1
            continue
        if c in '\'"':
            quote = c
            out.append(c)
            i += 1
            continue
        # A comment starts at a word boundary; an escaped character (`\ `) is not one.
        if c == '#' and (not out or out[-1] in (' ', '\t', ';', '&', '|', '(', ')', ' ; ')):
            end = cmd.find('\n', i)
            i = n if end < 0 else end
            continue
        if cmd.startswith('<<<', i):  # a here-string, not a here-document
            out.append('<<<')
            i += 3
            continue
        line_so_far = ''.join(out[line_start:])
        if cmd.startswith('<<', i) and line_so_far.count('((') <= line_so_far.count('))'):  # not $((1<<2))
            j = i + 2
            strip_tabs = cmd.startswith('-', j)
            j += strip_tabs
            while j < n and cmd[j] in ' \t':
                j += 1
            word, wquote = [], None
            while j < n and (wquote or cmd[j] not in ' \t\n;&|()<>'):
                ch = cmd[j]
                if wquote:
                    wquote = None if ch == wquote else wquote
                elif ch in '\'"':
                    wquote = ch
                word.append(ch)
                j += 1
            raw = ''.join(word)
            delim = re.sub(r'[\\\'"]', '', raw)
            if delim:
                before = ''.join(out)  # inside an open $( <( >( ( or backtick, the output may be run
                nested = before.count('(') > before.count(')') or before.count('`') % 2 == 1
                pending.append((delim, strip_tabs, raw != delim, nested))
                out.append(' ')
                i = j
                continue
        if c == '\n':
            line = ''.join(out[line_start:])
            out.append(' ; ')
            i += 1
            for delim, strip_tabs, quoted, nested in pending:
                body, found = [], False
                while i < n:
                    end = cmd.find('\n', i)
                    text = cmd[i:] if end < 0 else cmd[i:end]
                    i = n if end < 0 else end + 1
                    if (text.lstrip('\t') if strip_tabs else text) == delim:
                        found = True
                        break
                    body.append(text)
                if not found:
                    return ''.join(out), bodies, False
                bodies.append(('\n'.join(body), quoted, feeds_shell(line, nested)))
            pending, line_start = [], len(out)
            continue
        out.append(c)
        i += 1
    return ''.join(out), bodies, not pending


def split_commands(cmd):
    """Split a shell string into simple commands (word lists); raises ValueError on bad quoting.

    Expects text from strip_heredocs (comments removed, lines joined), so `#` is an ordinary character.
    """
    lex = shlex.shlex(cmd.replace('\n', ' ; '), posix=True, punctuation_chars=';&|()')
    lex.whitespace_split = True
    lex.commenters = ''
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
    joined = os.path.normpath(os.path.join(cwd, path))
    # Symlinks resolve; a trailing `/` follows the last one too, otherwise the link itself is the target.
    p = Path(os.path.realpath(joined) if path.endswith('/')
             else os.path.join(os.path.realpath(os.path.dirname(joined)), os.path.basename(joined)))
    if AGENT_BASE and any(q.parent == Path(AGENT_BASE) and q.name.startswith('agent-') for q in (p, *p.parents)):
        return True
    return any(Path(r) in p.parents for r in (os.path.realpath(x) for x in TEMP_ROOTS + EXTRA_ROOTS))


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
    text, bodies, terminated = strip_heredocs(cmd)
    if not terminated:  # a here-document never ends: block when a deleting word appears at all
        return ['<unterminated here-document>'] if deleting_word(cmd) else []
    bad = []
    try:
        for words in split_commands(text):
            bad += offending(words, cwd) or []
    except ValueError:  # unbalanced quotes: block when a deleting word appears outside the bodies
        if deleting_word(text):
            bad.append('<unparseable command>')
    for m in SUBSTITUTION.finditer(text):
        bad += analyze(m.group(1) or m.group(2), cwd, depth + 1)
    for body, quoted, shell in bodies:
        if shell:  # e.g. `bash <<EOF`: the body is a script
            bad += analyze(body, cwd, depth + 1)
        elif not quoted:  # an unquoted delimiter still expands $(...) and `...` in the body
            for m in SUBSTITUTION.finditer(body):
                bad += analyze(m.group(1) or m.group(2), cwd, depth + 1)
    return bad


def state_tmp():
    """`<state-root>/tmp`, where rules/shell-commands.md keeps agent temp folders ('' if unresolvable)."""
    inst_dir = str(INSTALL_ROOT / 'install')
    sys.path.insert(0, inst_dir)
    try:
        from loome_install.common import Scope, resolve_state_root
        host = INSTALL_ROOT.parent
        home = Path(os.path.expanduser('~')).resolve()
        scope = Scope('user' if host == home else 'repo', host, INSTALL_ROOT)
        return os.path.join(resolve_state_root(scope)[0], 'tmp')
    except Exception:  # an unreadable config must not break the session; the guard then just exempts less
        return ''
    finally:
        if sys.path and sys.path[0] == inst_dir:
            sys.path.pop(0)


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
        global EXPAND_TMPDIR, EXTRA_ROOTS, AGENT_BASE
        if CWD_CHANGE.search(cmd):  # relative paths may no longer mean `cwd`: judge them against `/`
            cwd = '/'
        EXPAND_TMPDIR = not TMPDIR_ASSIGNED.search(cmd)  # the command may redefine $TMPDIR
        EXTRA_ROOTS = [os.path.join(data.get('cwd') or os.getcwd(), 'local', 'tmp')]  # workspace-local agent temp dir
        base = state_tmp()
        AGENT_BASE = os.path.realpath(base) if base else ''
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
    import hook_timing

    sys.exit(hook_timing.run("rm_guard", main))
