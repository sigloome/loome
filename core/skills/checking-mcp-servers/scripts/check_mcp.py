#!/usr/bin/env python3
"""Handshake check for stdio MCP servers (initialize -> tools/list). Read-only.

Usage: check_mcp.py [path]

The file format is detected from its content:
  * loome connectors file ("servers": {name: {command, args, env: {VAR: {"value": ...} | {"secret": NAME}}} | {url}}):
    stdio servers that have secret env entries are launched through
    `python3 <config>/../install/loome.py secret-exec --env VAR=NAME ... -- command args...`
    so secret values are resolved at start and never read or printed here.
  * host MCP file ("mcpServers": {name: {command, args, env}}): launched directly (env passed as-is).

Default path: <loome>/config/connectors.json when it exists, else .mcp.json in the current directory.
"""
import concurrent.futures
import json
import os
import select
import signal
import subprocess
import sys
import time
from pathlib import Path


def default_config():
    """Pick the default file: the loome connectors file if present, else .mcp.json in cwd."""
    candidates = []
    # Repo-level install first (marked by its install ledger), then the user-level install.
    repo_install = Path('.loome')
    if (repo_install / 'install-ledger.json').exists():
        candidates.append(repo_install / 'config' / 'connectors.json')
    candidates.append(Path.home() / '.loome' / 'config' / 'connectors.json')
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return Path('.mcp.json')


def build_launch(name, config, loome_file):
    """Return (argv, env) for one stdio server, or None if it is not a stdio server.

    loome_file is the connectors file path for the loome format, else None.
    """
    if 'command' not in config:
        return None  # url (HTTP/SSE) servers are not checked
    command = [config['command'], *config.get('args', [])]
    env = dict(os.environ)
    if loome_file is None:
        env.update(config.get('env', {}))
        return command, env
    secret_flags = []
    for var, entry in config.get('env', {}).items():
        if isinstance(entry, dict) and 'secret' in entry:
            secret_flags += ['--env', var + '=' + entry['secret']]
        elif isinstance(entry, dict) and 'value' in entry:
            env[var] = str(entry['value'])
        else:
            raise RuntimeError('env ' + var + ' must be {"value": ...} or {"secret": NAME}')
    if secret_flags:
        # <config>/../install/loome.py, next to the connectors file's config directory.
        loome_py = loome_file.resolve().parent.parent / 'install' / 'loome.py'
        if not loome_py.exists():
            raise RuntimeError('secret env needs ' + str(loome_py) + ', which does not exist')
        command = [sys.executable, str(loome_py), 'secret-exec', *secret_flags, '--', *command]
    return command, env


def check(name, config, loome_file):
    try:
        launch = build_launch(name, config, loome_file)
    except Exception as error:
        print(name + ': ' + str(error), flush=True)
        return
    if launch is None:
        return
    command, env = launch
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    except OSError as error:
        print(name + ': cannot start: ' + str(error.strerror), flush=True)
        return

    def send(body):
        process.stdin.write((json.dumps(body) + '\n').encode())
        process.stdin.flush()

    buffer = b''

    def receive(identifier):
        nonlocal buffer
        end = time.monotonic() + 120
        while time.monotonic() < end:
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if message.get('id') == identifier:
                    return message
            if process.poll() is not None:
                raise RuntimeError('process exited with code ' + str(process.returncode))
            if select.select([process.stdout], [], [], 1)[0]:
                buffer += os.read(process.stdout.fileno(), 65536)
        raise TimeoutError('MCP response timeout')

    try:
        send({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
              'params': {'protocolVersion': '2024-11-05', 'capabilities': {},
                         'clientInfo': {'name': 'local-mcp-check', 'version': '1.0'}}})
        reply = receive(1)
        if 'error' in reply:
            raise RuntimeError('initialize returned an error')
        send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        send({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})
        reply = receive(2)
        if 'error' in reply:
            raise RuntimeError('tools/list returned an error')
        print(name + ': handshake OK, ' + str(len(reply.get('result', {}).get('tools', []))) + ' tools', flush=True)
    except Exception as error:
        print(name + ': ' + str(error), flush=True)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def main():
    config_path = Path(sys.argv[1]) if len(sys.argv) > 1 else default_config()
    document = json.loads(config_path.read_text())
    if 'servers' in document:
        servers, loome_file = document['servers'], config_path
    else:
        servers, loome_file = document['mcpServers'], None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(check, name, config, loome_file) for name, config in servers.items()]
        for future in futures:
            future.result()


if __name__ == '__main__':
    main()
