#!/usr/bin/env python3
"""`trash` for both arms: macOS /usr/bin/trash, but into a folder of the arm.

    trash_shim.py <folder> [-h] [-s] [-v] FILE...

Both harnesses tell the agent to delete with `trash`, and the real one writes to the owner's Trash, which
run/confine.py denies. Options, messages and exit codes follow the real tool (macOS 27): options only
before the first file, 1 for an unknown option, 5 when a file could not be moved. Standard library only.
"""
import errno
import fcntl
import os
import shutil
import sys

USAGE = "trash [-h][--help][-s][--stopOnError][-v][--verbose] fileToMoveToTrash..."


def free_name(folder, name):
    stem, ext = os.path.splitext(name)
    target, n = os.path.join(folder, name), 2
    while os.path.lexists(target):
        target, n = os.path.join(folder, f"{stem} {n}{ext}"), n + 1
    return target


def move(path, folder):
    target = free_name(folder, os.path.basename(path))
    try:
        os.rename(path, target)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # Another volume. A link is moved, not followed; a failed move leaves the original.
        shutil.move(path, target)
    return target


def main(folder, argv):
    stop = verbose = False
    i = 0
    while i < len(argv) and argv[i].startswith("-") and argv[i] != "--":
        if argv[i] in ("-h", "--help"):
            print(USAGE)
            return 0
        if argv[i] in ("-s", "--stopOnError"):
            stop = True
        elif argv[i] in ("-v", "--verbose"):
            verbose = True
        else:
            print(f"# Un-recognized argument {argv[i]} at index {i + 1}", file=sys.stderr)
            return 1
        i += 1
    code = 0
    os.makedirs(folder, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)  # two calls at once must not pick the same free name
    for arg in argv[i:]:
        path = os.path.abspath(arg)
        try:
            os.lstat(path)
            target = move(path, folder)
        except (OSError, shutil.Error) as e:
            missing = isinstance(e, FileNotFoundError)
            why = (f'Code=4 "The file “{os.path.basename(path)}” doesn’t exist."' if missing else
                   f'Code=513 "“{os.path.basename(path)}” couldn’t be moved to the trash because you don’t have permission to access it."')
            print(f"# Error attempting to move {path} to the trash folder, Error Domain=NSCocoaErrorDomain {why}", file=sys.stderr)
            code = 5
            if stop:
                print("Terminating due to errors.")
                break
        else:
            if verbose:
                print(f'# Moved "{path}" to "{target}"')
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
