"""Read-only structural checks and explicit semantic attestation for repository specs.

The snapshot is supplied by snapshot_repo; this module neither invokes Git nor
executes validation commands. Results are evidence, not semantic review itself.
"""
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote, urlsplit


class SpecCheckError(ValueError):
    code = 'invalid_spec_input'


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _visible_markdown(content):
    lines = []
    fence = None
    for line in content.splitlines():
        match = re.match(r'^\s{0,3}(`{3,}|~{3,})', line)
        if match:
            marker = match.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            lines.append('')
        elif fence is None:
            lines.append(line)
        else:
            lines.append('')
    return '\n'.join(lines)


def _headings(content):
    lines = _visible_markdown(content).splitlines()
    headings = []
    for index, line in enumerate(lines):
        match = re.match(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$', line)
        if match:
            headings.append(match.group(1))
        elif index and re.match(r'^\s{0,3}(?:=+|-+)\s*$', line) and lines[index - 1].strip():
            headings.append(lines[index - 1].strip())
    return headings


def _anchors(content):
    seen = {}
    anchors = set()
    for heading in _headings(content):
        slug = re.sub(r'[^\w\- ]', '', re.sub(r'<[^>]+>', '', heading).lower()).replace(' ', '-')
        number = seen.get(slug, 0)
        seen[slug] = number + 1
        anchors.add(slug if not number else f'{slug}-{number}')
    anchors.update(re.findall(r'\b(?:id|name)=["\']([^"\']+)["\']', _visible_markdown(content)))
    return anchors


def _links(content):
    visible = _visible_markdown(content)
    visible = re.sub(r'(`+).*?\1', '', visible)
    references = {}
    for match in re.finditer(r'^\s{0,3}\[([^\]]+)\]:\s*(<[^>]+>|\S+)', visible, re.M):
        references[match.group(1).strip().casefold()] = match.group(2).strip('<>')
    links = [match.group(1) or match.group(2)
             for match in re.finditer(r'\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+["\'][^\n]*?["\'])?\s*\)', visible)]
    for match in re.finditer(r'\[([^\]]+)\]\[([^\]]*)\]', visible):
        label = (match.group(2) or match.group(1)).strip().casefold()
        links.append(references.get(label, '__unresolved_reference__/' + label))
    for match in re.finditer(r'(?<!!)\[([^\]\n]+)\](?![(:\[])', visible):
        target = references.get(match.group(1).strip().casefold())
        if target:
            links.append(target)
    return links


def _safe_path(root, value, base=None):
    if not _text(value) or '\\' in value or '\x00' in value:
        raise SpecCheckError('unsafe path')
    candidate = PurePosixPath(value)
    if candidate.is_absolute():
        raise SpecCheckError('absolute path is not allowed')
    lexical = (base or root) / value
    resolved = lexical.resolve()
    if not resolved.is_relative_to(root) or '.git' in lexical.relative_to(root).parts:
        raise SpecCheckError('path escapes repository or enters Git metadata')
    return resolved


def check_specs(profile, snapshot, attestations):
    """Check declared documents and return passed, blocked, or stale.

    Structural failures take precedence over stale evidence. Runtime/read-only
    roles may explicitly attest non-applicability when documents are empty.
    changed_files and unchanged_reason do not imply semantic correctness.
    """
    if not all(isinstance(value, dict) for value in (profile, snapshot, attestations)):
        raise SpecCheckError('profile, snapshot and attestations must be objects')
    if not _text(snapshot.get('repo_path')) or not _text(snapshot.get('fingerprint')):
        raise SpecCheckError('snapshot requires repo_path and fingerprint')
    tracked = snapshot.get('tracked_files')
    if not isinstance(tracked, list) or not all(isinstance(path, str) for path in tracked):
        raise SpecCheckError('snapshot requires tracked_files strings')
    root = Path(snapshot['repo_path']).resolve()
    if not root.is_dir():
        raise SpecCheckError('snapshot repository does not exist')
    issues = []
    checked = []
    role = profile.get('role')
    if not _text(profile.get('repo_id')):
        issues.append('profile requires repo_id')
    if role not in ('modify', 'runtime', 'read'):
        issues.append('profile role must be modify, runtime or read')
    for field in ('documents', 'index_paths', 'rule_sources'):
        if not isinstance(profile.get(field), list):
            issues.append(f'profile requires explicit {field} list')
    documents = profile.get('documents') if isinstance(profile.get('documents'), list) else []
    if role == 'modify' and not documents:
        issues.append('modify role requires explicit documents')
    non_applicable = role in ('runtime', 'read') and not documents
    if role in ('runtime', 'read') and not _text(attestations.get('not_applicable_reason')):
        issues.append('runtime/read requires explicit not_applicable_reason')
    if not non_applicable:
        review = attestations.get('semantic_review')
        if not isinstance(review, dict) or review.get('status') != 'passed' or not all(
                _text(review.get(field)) for field in ('reviewer', 'evidence')):
            issues.append('semantic review requires passed status, reviewer and evidence')

    cache = {}
    tracked_set = set(tracked)

    def read_declared(value, kind):
        try:
            if isinstance(value, str) and '..' in PurePosixPath(value).parts:
                raise SpecCheckError('profile path traversal is not allowed')
            path = _safe_path(root, value)
            relative = path.relative_to(root).as_posix()
            if relative not in tracked_set:
                issues.append(f'{kind} must be Git tracked: {value}')
                return None
            if not path.is_file():
                issues.append(f'{kind} file is missing: {value}')
                return None
            cache[path] = path.read_text(encoding='utf-8')
            checked.append(relative)
            return path
        except (ValueError, OSError, UnicodeError):
            issues.append(f'{kind} invalid or unreadable path: {value}')
            return None

    def local_links(path):
        linked = set()
        for target in _links(cache[path]):
            try:
                url = urlsplit(target)
                if url.scheme.lower() == 'file':
                    issues.append(f'unsupported local URI in {path.relative_to(root)}: {target}')
                    continue
                if url.scheme or url.netloc:
                    continue
                target_path = _safe_path(root, unquote(url.path) or path.name, path.parent)
                linked.add(target_path)
                if not target_path.exists():
                    issues.append(f'broken local link in {path.relative_to(root)}: {target}')
                elif target_path.is_file() and target_path.relative_to(root).as_posix() not in tracked_set:
                    issues.append(f'local link target must be Git tracked: {target}')
                elif target_path.is_dir() and not any(
                        item.startswith(target_path.relative_to(root).as_posix().rstrip('/') + '/')
                        for item in tracked_set):
                    issues.append(f'local link directory has no Git tracked contents: {target}')
                elif url.fragment:
                    if not target_path.is_file():
                        issues.append(f'link anchor target is not a file: {target}')
                        continue
                    content = cache.get(target_path)
                    if content is None:
                        content = target_path.read_text(encoding='utf-8')
                    if unquote(url.fragment) not in _anchors(content):
                        issues.append(f'missing local anchor in {path.relative_to(root)}: {target}')
            except (ValueError, OSError, UnicodeError):
                issues.append(f'unsafe or unreadable local link path in {path.relative_to(root)}: {target}')
        return linked

    document_paths = []
    for document in documents:
        if not isinstance(document, dict):
            issues.append('documents entries must be objects')
            continue
        headings = document.get('required_headings')
        if not isinstance(headings, list) or not all(_text(value) for value in headings):
            issues.append('document requires explicit required_headings list')
            continue
        if not isinstance(document.get('links'), bool):
            issues.append('document requires explicit links boolean')
            continue
        path = read_declared(document.get('path'), 'document')
        if path is None:
            continue
        document_paths.append(path)
        actual = _headings(cache[path])
        for heading in headings:
            if heading not in actual:
                issues.append(f'missing required heading in {document["path"]}: {heading}')
        if document['links']:
            local_links(path)

    index_links = set()
    index_paths = profile.get('index_paths', [])
    if isinstance(index_paths, list):
        for value in index_paths:
            path = read_declared(value, 'index')
            if path:
                index_links.update(local_links(path))
        if index_paths:
            for path in document_paths:
                if path not in index_links:
                    issues.append(f'index does not link document: {path.relative_to(root)}')
    rule_sources = profile.get('rule_sources', [])
    if isinstance(rule_sources, list):
        for value in rule_sources:
            read_declared(value, 'rule source')
    stale = attestations.get('fingerprint') != snapshot['fingerprint']
    if stale:
        issues.append('attestation fingerprint does not match full repository snapshot')
    structural_issues = len(issues) - int(stale)
    status = 'blocked' if structural_issues else 'stale' if stale else 'passed'
    return {'status': status, 'issues': issues, 'repo_id': profile.get('repo_id'),
            'fingerprint': snapshot['fingerprint'], 'checked_documents': sorted(set(checked)),
            'not_applicable': non_applicable}
