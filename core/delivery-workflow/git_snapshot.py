"""Hash actual Git inputs without exposing remote credentials or file content."""
import hashlib
import os
from pathlib import Path
import subprocess


def _git(path, *args):
    try:
        return subprocess.check_output(['git', '-C', str(path), *args], stderr=subprocess.DEVNULL)
    except (subprocess.CalledProcessError, OSError) as exc:
        raise ValueError('Git repository inspection failed') from exc


def snapshot_repo(repo_path):
    root = Path(_git(repo_path, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
    head = _git(root, 'rev-parse', 'HEAD').decode().strip()
    index = _git(root, 'ls-files', '--stage', '-z')
    gitlinks = {os.fsdecode(entry.split(b'\t', 1)[1]) for entry in index.split(b'\0')
                if entry.startswith(b'160000 ')}
    tracked = sorted(set(os.fsdecode(p) for p in _git(root, 'ls-files', '-z').split(b'\0') if p))
    untracked = [os.fsdecode(p) for p in _git(root, 'ls-files', '--others', '--exclude-standard', '-z').split(b'\0') if p]
    changed = set(os.fsdecode(p) for p in _git(root, 'diff', '--name-only', '-z', 'HEAD').split(b'\0') if p)
    changed.update(untracked)
    digest = hashlib.sha256(head.encode() + b'\0' + index)
    for name in sorted(set(tracked + untracked)):
        p = root / name
        digest.update(os.fsencode(name) + b'\0')
        if p.is_symlink():
            digest.update(b'link\0' + os.fsencode(os.readlink(p)))
        elif p.is_file():
            digest.update(b'file\0')
            digest.update(b'executable\0' if p.stat().st_mode & 0o111 else b'nonexecutable\0')
            with p.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
        elif p.is_dir():
            if name in gitlinks and (p / '.git').exists():
                nested_root = Path(_git(p, 'rev-parse', '--show-toplevel').decode().strip()).resolve()
                if nested_root != p.resolve():
                    raise ValueError('Submodule root does not match its Git entry')
                digest.update(b'submodule\0' + snapshot_repo(p)['fingerprint'].encode())
            else:
                # Uninitialized gitlinks can make Git climb to the parent repository.
                digest.update(b'uninitialized-gitlink\0' if name in gitlinks else b'directory\0')
        else:
            digest.update(b'missing\0')
        digest.update(b'\0')
    common = _git(root, 'rev-parse', '--path-format=absolute', '--git-common-dir').strip()
    return {'repo_path': str(root), 'head': head, 'fingerprint': digest.hexdigest(),
            'tracked_files': tracked, 'changed_files': sorted(changed),
            'repo_identity': hashlib.sha256(common).hexdigest()}
