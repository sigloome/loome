"""Tool-agnostic media attachment validation, local storage, extraction, and prompt formatting.

Stores private attachment files strictly under `<state-root>/attachments/<safe-item-ref>/`
(0700 dirs, 0600 files, O_NOFOLLOW, atomic writes), never inside shared project repositories.
Remote platform media fetchers live under `adapters/<source>/intake/media.py`.

Python standard library only.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urljoin, urlparse, urlunparse

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 100 * 1024 * 1024
FFMPEG_TIMEOUT_S = 15
ATTACHMENT_ROLES = ("input", "verification")
CALLBACK_MEDIA_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_CALLBACK_MEDIA_COUNT = 5
MAX_CALLBACK_MEDIA_BYTES = 10 * 1024 * 1024
RELAY_MEDIA_DIRNAME = "relay_media"
MAX_RELAY_MEDIA_COUNT = 3
MAX_RELAY_MEDIA_BYTES = 1 * 1024 * 1024

IMAGE_EXT_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}
VIDEO_EXT_MIME: dict[str, str] = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".m4v": "video/x-m4v",
}
IMAGE_EXTS = frozenset(IMAGE_EXT_MIME)
VIDEO_EXTS = frozenset(VIDEO_EXT_MIME)
SUPPORTED_EXTS = IMAGE_EXTS | VIDEO_EXTS

_VIDEO_FTYP_BRANDS: dict[bytes, str] = {
    b"isom": "video/mp4",
    b"iso2": "video/mp4",
    b"iso3": "video/mp4",
    b"iso4": "video/mp4",
    b"iso5": "video/mp4",
    b"iso6": "video/mp4",
    b"mp41": "video/mp4",
    b"mp42": "video/mp4",
    b"avc1": "video/mp4",
    b"qt  ": "video/quicktime",
    b"m4v ": "video/x-m4v",
    b"m4vh": "video/x-m4v",
    b"m4vp": "video/x-m4v",
    b"3gp4": "video/mp4",
    b"3gp5": "video/mp4",
    b"3gp6": "video/mp4",
    b"3g2a": "video/mp4",
    b"dash": "video/mp4",
    b"f4v ": "video/mp4",
}
_REJECTED_FTYP_BRANDS = frozenset({
    b"m4a ", b"m4b ", b"m4p ", b"heic", b"heix", b"hevc", b"hevx",
    b"mif1", b"msf1", b"avif", b"avis", b"jp2 ",
})

_SAFE_ADAPTER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_SAFE_REF_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

_MD_LINK_RE = re.compile(
    r"(!)?\[([^\]]*)\]\(\s*(?:<([^>\s]+)>|([^\s)]+))(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)"
)
_HTML_MEDIA_TAG_RE = re.compile(
    r"<(?:img|video|source)\b[^>]*?\bsrc\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s\"'<>`]+))",
    re.IGNORECASE,
)


class MediaError(ValueError):
    def __init__(self, message: str, code: str = "invalid", extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def sniff_image_bytes(data: bytes) -> str | None:
    """Return image MIME type if `data` starts with known magic bytes, else None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 2:
        return None
    buf = bytes(data[:16])
    if buf.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if buf.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if buf[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(buf) >= 12 and buf[:4] == b"RIFF" and buf[8:12] == b"WEBP":
        return "image/webp"
    if buf[:2] == b"BM":
        return "image/bmp"
    return None


def sniff_video_bytes(data: bytes) -> str | None:
    """Return video MIME type if `data` matches supported video container magic bytes, else None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 8:
        return None
    head = bytes(data[:64])
    box_size = int.from_bytes(head[:4], "big")
    box_type = head[4:8]
    if box_type == b"ftyp":
        if len(head) < 12 or not (12 <= box_size <= 4096):
            return None
        brand = head[8:12].lower()
        if brand in _REJECTED_FTYP_BRANDS:
            return None
        return _VIDEO_FTYP_BRANDS.get(brand)
    if box_type in (b"moov", b"mdat", b"wide", b"free"):
        if box_size not in (0, 1) and not (8 <= box_size <= MAX_VIDEO_BYTES):
            return None
        return "video/mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        if b"webm" in head.lower():
            return "video/webm"
        return "video/x-matroska"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "video/x-msvideo"
    return None


def validate_media_bytes(data: bytes, ext: str) -> tuple[str, str]:
    """Validate `data` against extension `ext` and magic bytes; return `(kind, mime)`."""
    norm_ext = (ext or "").strip().lower()
    if norm_ext in IMAGE_EXTS:
        if not data:
            raise MediaError("image attachment is empty", "invalid")
        if len(data) > MAX_IMAGE_BYTES:
            raise MediaError(
                f"image attachment exceeds max size ({len(data)} > {MAX_IMAGE_BYTES} bytes)",
                "usage",
            )
        mime = sniff_image_bytes(data)
        if mime is None:
            raise MediaError(f"file with extension {norm_ext!r} failed image magic-byte validation", "invalid")
        return "image", mime
    if norm_ext in VIDEO_EXTS:
        if not data:
            raise MediaError("video attachment is empty", "invalid")
        if len(data) > MAX_VIDEO_BYTES:
            raise MediaError(
                f"video attachment exceeds max size ({len(data)} > {MAX_VIDEO_BYTES} bytes)",
                "usage",
            )
        mime = sniff_video_bytes(data)
        if mime is None:
            raise MediaError(f"file with extension {norm_ext!r} failed video magic-byte validation", "invalid")
        return "video", mime
    raise MediaError(f"unsupported attachment extension {norm_ext!r}", "usage")


def safe_item_ref(item_ref: str) -> str:
    """Sanitize `item_ref` to a single safe directory component (no traversal or separators)."""
    cleaned = _SAFE_REF_RE.sub("-", str(item_ref or "").strip()).strip("-.")
    if not cleaned or cleaned in (".", ".."):
        raise MediaError(f"invalid work item ref for attachments directory: {item_ref!r}", "usage")
    return cleaned[:96]


def _ensure_private_dir(path: Path) -> Path:
    if path.is_symlink():
        raise MediaError(f"{path}: refusing symlinked attachments directory", "security")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise MediaError(f"{path}: refusing symlinked attachments directory", "security")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def attachments_dir_for(state_root: str | Path, item_ref: str) -> Path:
    """Return `<state-root>/attachments/<safe-item-ref>/` without creating it."""
    sr = Path(state_root).expanduser()
    if sr.is_symlink():
        raise MediaError(f"{sr}: refusing symlinked state_root", "security")
    base = sr.resolve() / "attachments"
    safe_ref = safe_item_ref(item_ref)
    return base / safe_ref


def is_contained_attachment_path(
    state_root: str | Path | None,
    item_ref: str,
    path: str | Path | None,
) -> bool:
    """True when `path` is a non-symlink regular file strictly inside `<state-root>/attachments/<safe-ref>/`."""
    if state_root is None or not path or not isinstance(path, (str, Path)) or not str(path).strip():
        return False
    try:
        item_dir = attachments_dir_for(state_root, item_ref)
    except MediaError:
        return False
    att_root = item_dir.parent
    if att_root.is_symlink() or item_dir.is_symlink() or not item_dir.is_dir():
        return False
    cand = Path(str(path))
    if not cand.is_absolute():
        return False
    try:
        resolved_dir = item_dir.resolve(strict=True)
        resolved_cand = cand.resolve(strict=True)
    except OSError:
        return False
    if resolved_cand == resolved_dir or not resolved_cand.is_relative_to(resolved_dir):
        return False
    # Require `cand` itself to be lexically inside `item_dir` (or `resolved_dir`) and walk every
    # segment from `item_dir` to `cand` so external symlinked directories cannot masquerade.
    if cand.is_relative_to(item_dir):
        lex_rel = cand.relative_to(item_dir)
    elif cand.is_relative_to(resolved_dir):
        lex_rel = cand.relative_to(resolved_dir)
    else:
        return False
    if not lex_rel.parts:
        return False
    cur = item_dir
    for part in lex_rel.parts:
        if part in ("", ".", ".."):
            return False
        cur = cur / part
        if cur.is_symlink():
            return False
    try:
        st = os.lstat(cand)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return False
    return True


def strip_uncontained_paths(
    state_root: str | Path | None,
    item_ref: str,
    entries: Iterable[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Strip any missing, symlinked, or out-of-containment `local_path`/`preview_path` from attachment dicts."""
    out: list[dict[str, Any]] = []
    for raw in entries or ():
        if not isinstance(raw, dict):
            continue
        cur = dict(raw)
        lp = cur.get("local_path")
        if lp is not None and not is_contained_attachment_path(state_root, item_ref, lp):
            cur.pop("local_path", None)
        pp = cur.get("preview_path")
        if pp is not None and not is_contained_attachment_path(state_root, item_ref, pp):
            cur.pop("preview_path", None)
        out.append(cur)
    return out


def ensure_attachments_dir(state_root: str | Path, item_ref: str) -> Path:
    """Create and return `<state-root>/attachments/<safe-item-ref>/` with mode 0700."""
    target = attachments_dir_for(state_root, item_ref)
    _ensure_private_dir(target.parent)
    _ensure_private_dir(target)
    resolved_base = target.parent.resolve()
    resolved_target = target.resolve()
    if resolved_target.parent != resolved_base:
        raise MediaError(f"attachments directory escapes {resolved_base}", "security")
    return resolved_target


def sanitize_filename(name: str, *, fallback_ext: str = "") -> str:
    """Return a safe single basename preserving supported extension."""
    base = Path(str(name or "").replace("\\", "/")).name
    if not base or base in (".", ".."):
        base = "attachment"
    stem, ext = os.path.splitext(base)
    ext_lower = ext.lower()
    if ext_lower not in SUPPORTED_EXTS and fallback_ext.lower() in SUPPORTED_EXTS:
        ext_lower = fallback_ext.lower()
        stem = base
    safe_stem = _SAFE_FILENAME_RE.sub("_", stem).strip("._-") or "attachment"
    safe_stem = safe_stem[:80]
    return f"{safe_stem}{ext_lower}"


def _write_atomic_bytes(dest: Path, data: bytes) -> Path:
    parent = dest.parent
    _ensure_private_dir(parent)
    if dest.is_symlink():
        raise MediaError(f"{dest}: refusing to overwrite symlink", "security")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", dir=str(parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if dest.is_symlink():
            raise MediaError(f"{dest}: refusing to overwrite symlink", "security")
        os.replace(tmp_name, dest)
        os.chmod(dest, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return dest


def generate_video_preview(video_path: Path, *, timeout: int = FFMPEG_TIMEOUT_S) -> Path | None:
    """Best-effort contact-sheet storyboard `<filename>.frames.jpg` using `ffmpeg`; never raises."""
    if not isinstance(video_path, Path) or video_path.is_symlink() or not video_path.is_file():
        return None
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    preview = video_path.with_name(f"{video_path.name}.frames.jpg")
    if preview.is_symlink():
        return None
    if preview.is_file() and preview.stat().st_size > 0:
        return preview

    duration: float | None = None
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            probe = subprocess.run(
                [ffprobe_bin, "-v", "error", "-protocol_whitelist", "file",
                 "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=min(5, timeout),
            )
            if probe.returncode == 0 and probe.stdout.strip():
                val = float(probe.stdout.strip())
                if val > 0:
                    duration = val
        except (OSError, ValueError, subprocess.SubprocessError):
            duration = None

    fps = min(2.0, 9.0 / max(duration, 0.5)) if duration else 1.0
    fd, tmp_name = tempfile.mkstemp(prefix=f".{preview.name}.", suffix=".jpg", dir=str(video_path.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        attempts = (
            [ffmpeg_bin, "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file",
             "-i", str(video_path), "-vf", f"fps={fps:.4f},scale=320:-1,tile=3x3",
             "-frames:v", "1", "-q:v", "3", str(tmp_path)],
            [ffmpeg_bin, "-nostdin", "-y", "-v", "error", "-protocol_whitelist", "file",
             "-i", str(video_path), "-frames:v", "1", "-vf", "scale=480:-1",
             "-q:v", "3", str(tmp_path)],
        )
        for cmd in attempts:
            try:
                proc = subprocess.run(
                    cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=timeout,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
                if preview.is_symlink():
                    return None
                os.replace(tmp_path, preview)
                os.chmod(preview, 0o600)
                return preview
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return None


def store_attachment_bytes(
    state_root: str | Path,
    item_ref: str,
    name: str,
    data: bytes,
    *,
    origin: str = "local",
    role: str = "input",
    alt: str | None = None,
    source_url: str | None = None,
    project_path: str | None = None,
    secret: str | None = None,
) -> dict[str, Any]:
    """Validate and store `data` atomically in `<state-root>/attachments/<safe-item-ref>/`."""
    norm_role = (role or "input").strip().lower()
    if norm_role not in ATTACHMENT_ROLES:
        raise MediaError(
            f"attachment role must be one of {', '.join(ATTACHMENT_ROLES)}, got {role!r}",
            "usage",
        )
    safe_name = sanitize_filename(name)
    ext = os.path.splitext(safe_name)[1].lower()
    kind, mime = validate_media_bytes(data, ext)
    digest = hashlib.sha256(data).hexdigest()
    target_dir = ensure_attachments_dir(state_root, item_ref)
    dest = target_dir / safe_name

    # Avoid overwriting a distinct file that shares the same filename.
    if dest.is_symlink():
        raise MediaError(f"{dest}: refusing symlink target", "security")
    if dest.exists():
        existing_hash = None
        try:
            existing_hash = hashlib.sha256(dest.read_bytes()).hexdigest()
        except OSError:
            existing_hash = None
        if existing_hash != digest:
            stem, ext_part = os.path.splitext(safe_name)
            dest = target_dir / f"{stem[:64]}-{digest[:8]}{ext_part}"
            if dest.is_symlink():
                raise MediaError(f"{dest}: refusing symlink target", "security")

    if not dest.exists():
        _write_atomic_bytes(dest, data)
    else:
        try:
            os.chmod(dest, 0o600)
        except OSError:
            pass

    preview_path: str | None = None
    if kind == "video":
        preview = generate_video_preview(dest)
        if preview is not None:
            preview_path = str(preview)

    record: dict[str, Any] = {
        "name": dest.name,
        "kind": kind,
        "mime": mime,
        "sha256": digest,
        "bytes": len(data),
        "local_path": str(dest),
        "preview_path": preview_path,
        "source_url": source_url,
        "project_path": project_path,
        "secret": secret,
        "origin": origin or "local",
        "role": norm_role,
        "alt": alt.strip() if isinstance(alt, str) and alt.strip() else None,
    }
    return {k: v for k, v in record.items() if v is not None}


def _read_regular_file_limited(path: Path) -> bytes:
    """Read a regular non-symlink file with O_NOFOLLOW and pre-read size cap."""
    if not isinstance(path, Path):
        path = Path(path)
    if path.is_symlink():
        raise MediaError(f"{path}: refusing symlink attachment", "security")
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTS:
        raise MediaError(f"{path.name}: unsupported attachment extension {ext!r}", "usage")
    limit = MAX_IMAGE_BYTES if ext in IMAGE_EXTS else MAX_VIDEO_BYTES
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise MediaError(f"{path}: cannot open attachment ({exc})", "usage") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MediaError(f"{path}: attachment is not a regular file", "usage")
        if st.st_size <= 0:
            raise MediaError(f"{path}: attachment is empty", "invalid")
        if st.st_size > limit:
            raise MediaError(
                f"{path.name}: attachment exceeds max size ({st.st_size} > {limit} bytes)",
                "usage",
            )
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > limit:
        raise MediaError(
            f"{path.name}: attachment exceeds max size ({len(data)} > {limit} bytes)",
            "usage",
        )
    validate_media_bytes(data, ext)
    return data


def validate_local_attachment(raw_path: str | Path) -> Path:
    """Validate a local attachment path before creating/mutating records."""
    if not isinstance(raw_path, (str, Path)) or not str(raw_path).strip():
        raise MediaError("attachment path must be non-empty", "usage")
    path = Path(str(raw_path).strip()).expanduser()
    _read_regular_file_limited(path)
    return path


def ingest_local_attachments(
    state_root: str | Path,
    item_ref: str,
    paths: Iterable[str | Path],
    *,
    origin: str = "local",
    role: str = "input",
    alt: str | None = None,
) -> list[dict[str, Any]]:
    """Validate local image/video files (`O_NOFOLLOW`, size, magic bytes) and copy atomically to state root."""
    out: list[dict[str, Any]] = []
    for raw in paths:
        path = Path(str(raw).strip()).expanduser() if isinstance(raw, (str, Path)) else None
        if path is None or not str(path).strip():
            raise MediaError("attachment path must be non-empty", "usage")
        data = _read_regular_file_limited(path)
        rec = store_attachment_bytes(
            state_root, item_ref, path.name, data, origin=origin, role=role, alt=alt,
        )
        out.append(rec)
    return merge_attachments([], out)


def normalize_attachment_entry(entry: Any) -> dict[str, Any]:
    """Validate and normalize a structured attachment dict, omitting null fields."""
    if not isinstance(entry, dict):
        raise MediaError("attachment entry must be an object", "usage")
    name = entry.get("name")
    kind = entry.get("kind")
    if not isinstance(name, str) or not name.strip():
        raise MediaError("attachment entry requires a non-empty 'name'", "usage")
    if kind not in ("image", "video"):
        raise MediaError(f"attachment kind must be 'image' or 'video', got {kind!r}", "usage")
    allowed = (
        "name", "kind", "mime", "sha256", "bytes", "local_path",
        "preview_path", "source_url", "project_path", "secret", "origin", "role", "alt",
    )
    out: dict[str, Any] = {}
    for k in allowed:
        val = entry.get(k)
        if val is None or val == "":
            continue
        if k == "bytes":
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise MediaError("attachment 'bytes' must be a non-negative integer", "usage")
        elif not isinstance(val, str):
            raise MediaError(f"attachment {k!r} must be a string", "usage")
        elif k == "role":
            norm_role = val.strip().lower()
            if norm_role not in ATTACHMENT_ROLES:
                raise MediaError(
                    f"attachment role must be one of {', '.join(ATTACHMENT_ROLES)}, got {val!r}",
                    "usage",
                )
            val = norm_role
        out[k] = val
    return out


def _attachment_keys(entry: dict[str, Any]) -> list[tuple[Any, ...]]:
    keys: list[tuple[Any, ...]] = []
    if entry.get("sha256"):
        keys.append(("sha256", entry["sha256"]))
    if entry.get("source_url"):
        keys.append(("source_url", entry["source_url"]))
    if entry.get("project_path") and entry.get("secret") and entry.get("name"):
        keys.append(("upload", entry["project_path"], entry["secret"], entry["name"]))
    if entry.get("local_path"):
        keys.append(("local_path", entry["local_path"]))
    if not keys and entry.get("name"):
        keys.append(("name", entry.get("origin") or "", entry["name"]))
    return keys


def _merge_two_records(cur: dict[str, Any], inc: dict[str, Any]) -> dict[str, Any]:
    merged = dict(cur)
    for k in ("mime", "sha256", "bytes", "local_path", "preview_path",
              "source_url", "project_path", "secret", "origin", "name", "kind", "role", "alt"):
        inc_val = inc.get(k)
        cur_val = merged.get(k)
        if inc_val in (None, ""):
            continue
        if k in ("local_path", "preview_path", "sha256", "bytes", "mime"):
            if cur_val in (None, "") or (k in ("local_path", "preview_path") and not Path(str(cur_val)).is_file()):
                merged[k] = inc_val
        elif k == "role":
            # Legacy role-less records default to "input" and must never be upgraded to "verification".
            cur_role = str(cur_val or "").strip().lower() or "input"
            merged["role"] = cur_role
        elif cur_val in (None, ""):
            merged[k] = inc_val
    return {k: v for k, v in merged.items() if v is not None}


def merge_attachments(existing: Iterable[dict[str, Any]], incoming: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate and merge attachment records by sha256, source_url, or (project_path, secret, name)."""
    result: list[dict[str, Any]] = []
    key_index: dict[tuple[Any, ...], int] = {}

    def _add(raw: dict[str, Any]) -> None:
        item = normalize_attachment_entry(raw)
        keys = _attachment_keys(item)
        match_idx: int | None = None
        for k in keys:
            if k in key_index:
                match_idx = key_index[k]
                break
        if match_idx is None:
            idx = len(result)
            result.append(item)
            for k in keys:
                key_index[k] = idx
        else:
            merged = _merge_two_records(result[match_idx], item)
            result[match_idx] = merged
            for k in _attachment_keys(merged):
                key_index[k] = match_idx

    for e in existing or ():
        if isinstance(e, dict):
            _add(e)
    for e in incoming or ():
        if isinstance(e, dict):
            _add(e)
    return result


def extract_markdown_media(
    text: str | None,
    *,
    base_url: str | None = None,
    origin: str = "",
) -> list[dict[str, Any]]:
    """Extract generic image and video references from Markdown and HTML fragments."""
    if not isinstance(text, str) or not text.strip():
        return []

    parsed_base = urlparse(base_url.strip()) if isinstance(base_url, str) and base_url.strip() else None
    has_base = bool(parsed_base and parsed_base.scheme in ("http", "https") and parsed_base.netloc)

    def _parse_ref(raw_url: str) -> dict[str, Any] | None:
        cleaned = raw_url.strip() if isinstance(raw_url, str) else ""
        if not cleaned or cleaned.startswith(("data:", "javascript:", "mailto:", "#")):
            return None
        parsed = urlparse(cleaned)
        if parsed.scheme and parsed.scheme not in ("http", "https"):
            return None
        if parsed.scheme in ("http", "https") and not parsed.netloc:
            return None
        path = parsed.path or ""
        filename = unquote(Path(path).name) if path else ""
        if not filename:
            return None
        ext = os.path.splitext(filename)[1].lower()
        if ext in IMAGE_EXTS:
            kind, mime = "image", IMAGE_EXT_MIME[ext]
        elif ext in VIDEO_EXTS:
            kind, mime = "video", VIDEO_EXT_MIME[ext]
        else:
            return None
        if parsed.scheme in ("http", "https"):
            source_url: str | None = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
        elif has_base and parsed_base is not None:
            resolved = urlparse(urljoin(f"{parsed_base.scheme}://{parsed_base.netloc}/", cleaned.lstrip("/") if not cleaned.startswith("/") else cleaned))
            source_url = urlunparse((resolved.scheme, resolved.netloc, resolved.path, "", resolved.query, ""))
        else:
            source_url = None
        rec: dict[str, Any] = {
            "name": filename,
            "kind": kind,
            "mime": mime,
            "source_url": source_url,
            "origin": origin or "markdown",
            "role": "input",
        }
        return {k: v for k, v in rec.items() if v is not None}

    found: list[dict[str, Any]] = []
    for m in _MD_LINK_RE.finditer(text):
        url = (m.group(3) or m.group(4) or "").strip()
        entry = _parse_ref(url)
        if entry is not None:
            found.append(entry)
    for m in _HTML_MEDIA_TAG_RE.finditer(text):
        url = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        entry = _parse_ref(url)
        if entry is not None:
            found.append(entry)
    return merge_attachments([], found)


def _load_adapter_media_module(adapter: str, loome_root: Path | None = None):
    if not isinstance(adapter, str) or not _SAFE_ADAPTER_RE.fullmatch(adapter.strip()):
        return None
    base = Path(loome_root or LOOME_ROOT)
    adapters_dir = base / "adapters"
    adapter_dir = adapters_dir / adapter.strip()
    intake_dir = adapter_dir / "intake"
    media_file = intake_dir / "media.py"
    for p in (adapters_dir, adapter_dir, intake_dir, media_file):
        if p.is_symlink():
            return None
    if not media_file.is_file():
        return None
    try:
        if not media_file.resolve(strict=True).is_relative_to(intake_dir.resolve(strict=True)):
            return None
    except OSError:
        return None
    spec = importlib.util.spec_from_file_location(f"loome_adapter_media_{adapter.strip()}", media_file)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def discover_media_fetchers(loome_root: Path | None = None) -> list[Any]:
    """Discover adapter media fetcher modules under `adapters/*/intake/media.py`."""
    base = Path(loome_root or LOOME_ROOT)
    adapters_dir = base / "adapters"
    if adapters_dir.is_symlink() or not adapters_dir.is_dir():
        return []
    modules: list[Any] = []
    for path in sorted(adapters_dir.glob("*/intake/media.py")):
        adapter = path.parents[1].name
        mod = _load_adapter_media_module(adapter, loome_root=base)
        if mod is not None and callable(getattr(mod, "fetch_item_media", None)):
            modules.append(mod)
    return modules


def materialize_for_item(
    state_root: str | Path,
    item_ref: str,
    item: dict[str, Any],
    *,
    timeout: int = 30,
    loome_root: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Materialize local, summary-referenced, and adapter-fetched media for `item` into `<state-root>/attachments/`."""
    existing = strip_uncontained_paths(state_root, item_ref, item.get("attachments") or [])
    summary_refs = extract_markdown_media(
        item.get("summary") or "",
        base_url=next((u for u in (item.get("links") or ()) if isinstance(u, str) and u.strip()), None),
        origin="summary",
    )
    merged = merge_attachments(existing, summary_refs)
    warnings: list[str] = []

    # Refresh preview_path on contained local video files if ffmpeg is available.
    refreshed: list[dict[str, Any]] = []
    for entry in strip_uncontained_paths(state_root, item_ref, merged):
        cur = dict(entry)
        lp = cur.get("local_path")
        if lp and cur.get("kind") == "video" and not cur.get("preview_path"):
            prev = generate_video_preview(Path(lp))
            if prev is not None and is_contained_attachment_path(state_root, item_ref, prev):
                cur["preview_path"] = str(prev)
        refreshed.append(cur)
    merged = refreshed

    for mod in discover_media_fetchers(loome_root=loome_root):
        can_handle = getattr(mod, "can_handle", None)
        if callable(can_handle):
            try:
                if not can_handle(item, merged):
                    continue
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"media adapter check failed ({type(exc).__name__}: {exc})")
                continue
        try:
            fetched, adapter_warnings = mod.fetch_item_media(
                state_root,
                item_ref,
                item,
                existing=merged,
                timeout=timeout,
            )
            cleaned_fetched = strip_uncontained_paths(state_root, item_ref, fetched or ())
            merged = merge_attachments(merged, cleaned_fetched)
            warnings.extend(adapter_warnings or ())
        except Exception as exc:  # noqa: BLE001 - best-effort materialization never blocks runs
            warnings.append(f"media fetch failed ({type(exc).__name__}: {exc})")

    return strip_uncontained_paths(state_root, item_ref, merged), warnings


def format_media_prompt(
    attachments: Iterable[dict[str, Any]],
    warnings: Iterable[str] = (),
    *,
    max_items: int = 30,
) -> str:
    """Format a bounded Markdown block listing materialized attachments and fetch warnings."""
    items = [a for a in (attachments or ()) if isinstance(a, dict)]
    warn_list = [str(w).strip() for w in (warnings or ()) if isinstance(w, str) and str(w).strip()]
    if not items and not warn_list:
        return ""
    lines: list[str] = []
    if items:
        lines.append(
            "Attached media (inspect EVERY image and video/storyboard below using your file-read tool "
            "before deciding, reproducing, or coding):"
        )
        for entry in items[:max_items]:
            kind = entry.get("kind") or "media"
            name = entry.get("name") or "attachment"
            origin = entry.get("origin") or "unknown"
            lines.append(f"- [{kind}] {name} (origin: {origin})")
            if entry.get("local_path"):
                lines.append(f"  local_path: {entry['local_path']}")
            else:
                lines.append("  local_path: (not downloaded locally)")
            if entry.get("preview_path"):
                lines.append(f"  preview_path: {entry['preview_path']}")
            if entry.get("source_url"):
                raw_su = str(entry["source_url"])
                pu = urlparse(raw_su)
                safe_su = urlunparse((pu.scheme, pu.netloc, pu.path, "", "", "")) if (pu.scheme and pu.netloc) else raw_su.split("?", 1)[0]
                lines.append(f"  source_url: {safe_su}")
        if len(items) > max_items:
            lines.append(f"- ... ({len(items) - max_items} more attachment(s) omitted)")
    if warn_list:
        lines.append("Media fetch warnings:")
        for w in warn_list[:5]:
            lines.append(f"- {w[:300]}")
        if len(warn_list) > 5:
            lines.append(f"- ... ({len(warn_list) - 5} more warning(s))")
    if any(a.get("kind") == "image" and a.get("role", "input") != "verification" for a in items):
        lines.append(
            "Verification screenshots: this item includes input screenshot(s). "
            "After completing your fix, capture post-fix verification screenshot(s) when UI verification "
            "is possible and list their relative paths in `.loome-result.json`'s `screenshots` array "
            "so completion callbacks can attach them (never re-attach input screenshots)."
        )
    return "\n".join(lines) + "\n"


def _is_safe_basename(name: str | None) -> bool:
    """True when `name` is a single non-hidden filename with no path traversal, separators, or control chars."""
    if not isinstance(name, str) or not name or "\x00" in name:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in name):
        return False
    if name.startswith(".") or "/" in name or "\\" in name or ".." in name:
        return False
    return Path(name).name == name


def _safe_relay_id(relay_id: str | None) -> str | None:
    if not isinstance(relay_id, str):
        return None
    cleaned = relay_id.strip()
    if not cleaned or cleaned.startswith(".") or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_.-]{4,80}", cleaned):
        return None
    return cleaned


def relay_media_root(state_root: str | Path) -> Path:
    """Return `<state-root>/callbacks/relay_media/` without creating it."""
    sr = Path(state_root).expanduser()
    if sr.is_symlink():
        raise MediaError(f"{sr}: refusing symlinked state_root", "security")
    return sr.resolve() / "callbacks" / RELAY_MEDIA_DIRNAME


def relay_media_dir_for(state_root: str | Path, relay_id: str) -> Path:
    """Return `<state-root>/callbacks/relay_media/<safe-relay-id>/` without creating it."""
    rid = _safe_relay_id(relay_id)
    if rid is None:
        raise MediaError(f"invalid relay_id for relay media directory: {relay_id!r}", "usage")
    return relay_media_root(state_root) / rid


def had_input_images(attachments: Iterable[dict[str, Any]] | None) -> bool:
    """True when any attachment is an input image (`role != 'verification'` and `kind == 'image'`)."""
    for entry in attachments or ():
        if not isinstance(entry, dict):
            continue
        if entry.get("kind") != "image":
            continue
        role = str(entry.get("role") or "input").strip().lower()
        if role != "verification":
            return True
    return False


def _read_verified_image_bytes(path: Path, max_bytes: int) -> tuple[bytes, str] | None:
    """Read a regular non-symlink image file strictly bounded by `max_bytes`, checking magic bytes."""
    if path.is_symlink():
        return None
    ext = path.suffix.lower()
    if ext not in CALLBACK_MEDIA_EXTENSIONS:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    if not data or len(data) > max_bytes:
        return None
    mime = sniff_image_bytes(data)
    if mime is None:
        return None
    return data, mime


def list_verification_images(
    state_root: str | Path | None,
    item_ref: str,
    attachments: Iterable[dict[str, Any]] | None,
    *,
    max_count: int = MAX_CALLBACK_MEDIA_COUNT,
    max_bytes: int = MAX_CALLBACK_MEDIA_BYTES,
) -> list[dict[str, Any]]:
    """Return portable descriptors ONLY for `role == 'verification'` image attachments on disk."""
    if state_root is None or not attachments:
        return []
    try:
        safe_ref = safe_item_ref(item_ref)
        item_dir = attachments_dir_for(state_root, safe_ref)
    except MediaError:
        return []
    if item_dir.parent.is_symlink() or item_dir.is_symlink() or not item_dir.is_dir():
        return []

    out: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    for entry in attachments:
        if len(out) >= max_count:
            break
        if not isinstance(entry, dict):
            continue
        if str(entry.get("role") or "input").strip().lower() != "verification":
            continue
        if entry.get("kind") != "image":
            continue
        name = entry.get("name")
        if not _is_safe_basename(name):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext not in CALLBACK_MEDIA_EXTENSIONS:
            continue
        candidate = item_dir / name
        if not is_contained_attachment_path(state_root, safe_ref, candidate):
            continue
        read_res = _read_verified_image_bytes(candidate, max_bytes)
        if read_res is None:
            continue
        data, mime = read_res
        digest = hashlib.sha256(data).hexdigest()
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        alt = entry.get("alt")
        alt_str = str(alt).strip()[:160] if isinstance(alt, str) and alt.strip() else "Verification screenshot"
        out.append({
            "item_ref": safe_ref,
            "name": name,
            "sha256": digest,
            "mime": mime,
            "bytes": len(data),
            "role": "verification",
            "alt": alt_str,
        })
    return out


def _is_contained_file(base_dir: Path, filename: str) -> Path | None:
    if not _is_safe_basename(filename):
        return None
    if base_dir.is_symlink() or not base_dir.is_dir():
        return None
    # Reject symlinked callbacks / attachments parent dirs as well.
    if base_dir.parent.is_symlink():
        return None
    cand = base_dir / filename
    if cand.is_symlink():
        return None
    try:
        resolved_base = base_dir.resolve(strict=True)
        resolved_cand = cand.resolve(strict=True)
    except OSError:
        return None
    if resolved_cand == resolved_base or resolved_cand.parent != resolved_base:
        return None
    try:
        st = os.lstat(cand)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return resolved_cand


def resolve_media_file(
    state_root: str | Path | None,
    descriptor: dict[str, Any],
    *,
    relay_id: str | None = None,
    max_bytes: int = MAX_CALLBACK_MEDIA_BYTES,
) -> Path | None:
    """Resolve a portable media descriptor to a verified local image file path, or None.

    Lookup order:
      1. `<state-root>/callbacks/relay_media/<safe-relay-id>/<name>` (when `relay_id` is given)
      2. `<state-root>/attachments/<safe-item-ref>/<name>` (when `descriptor['item_ref']` is given)
    Verifies safe basename, no symlinks, image magic bytes, size cap, and optional `sha256`.
    """
    if state_root is None or not isinstance(descriptor, dict):
        return None
    if str(descriptor.get("role") or "input").strip().lower() != "verification":
        return None
    name = descriptor.get("name")
    if not _is_safe_basename(name):
        return None
    ext = os.path.splitext(name)[1].lower()
    if ext not in CALLBACK_MEDIA_EXTENSIONS:
        return None
    expected_sha = descriptor.get("sha256")
    if expected_sha is not None and not isinstance(expected_sha, str):
        return None
    expected_sha_clean = expected_sha.strip().lower() if isinstance(expected_sha, str) and expected_sha.strip() else None

    candidates: list[Path] = []
    if relay_id:
        try:
            rm_dir = relay_media_dir_for(state_root, relay_id)
            if not rm_dir.parent.is_symlink() and not rm_dir.parent.parent.is_symlink():
                found = _is_contained_file(rm_dir, name)
                if found is not None:
                    candidates.append(found)
        except MediaError:
            pass
    item_ref = descriptor.get("item_ref")
    if isinstance(item_ref, str) and item_ref.strip():
        try:
            att_dir = attachments_dir_for(state_root, item_ref)
            found = _is_contained_file(att_dir, name)
            if found is not None:
                candidates.append(found)
        except MediaError:
            pass

    for path in candidates:
        read_res = _read_verified_image_bytes(path, max_bytes)
        if read_res is None:
            continue
        data, _mime = read_res
        if expected_sha_clean is not None:
            if hashlib.sha256(data).hexdigest().lower() != expected_sha_clean:
                continue
        return path
    return None


def _compress_image_to_limit(src_path: Path, data: bytes, max_bytes: int) -> tuple[bytes, str, str] | None:
    """Return `(bytes, ext, mime)` within `max_bytes`, compressing via Pillow or macOS `sips` if needed."""
    ext = src_path.suffix.lower()
    mime = sniff_image_bytes(data)
    if mime is None:
        return None
    if len(data) <= max_bytes:
        return data, ext, mime

    # Attempt 1: Pillow (optional dependency)
    try:
        import io
        from PIL import Image  # type: ignore[import-not-found]

        with Image.open(io.BytesIO(data)) as img:
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            for max_dim in (1600, 1280, 1024, 800):
                work = img.copy()
                work.thumbnail((max_dim, max_dim))
                for quality in (80, 65, 50, 35):
                    buf = io.BytesIO()
                    work.save(buf, format="JPEG", quality=quality, optimize=True)
                    out = buf.getvalue()
                    if 0 < len(out) <= max_bytes and sniff_image_bytes(out) == "image/jpeg":
                        return out, ".jpg", "image/jpeg"
    except Exception:  # noqa: BLE001 - optional Pillow not installed or corrupt image
        pass

    # Attempt 2: macOS `sips` CLI (no external dependencies); write bytes to temp dir first to avoid TOCTOU.
    sips_bin = shutil.which("sips")
    if sips_bin:
        with tempfile.TemporaryDirectory(prefix="loome-sips-") as td:
            in_path = Path(td) / f"input{ext if ext in CALLBACK_MEDIA_EXTENSIONS else '.img'}"
            out_path = Path(td) / "compressed.jpg"
            try:
                in_path.write_bytes(data)
            except OSError:
                return None
            for max_dim, quality in ((1600, 75), (1280, 65), (1024, 55), (800, 45)):
                try:
                    proc = subprocess.run(
                        [
                            sips_bin,
                            "-s", "format", "jpeg",
                            "-s", "formatOptions", str(quality),
                            "-Z", str(max_dim),
                            str(in_path),
                            "--out", str(out_path),
                        ],
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        check=False,
                        timeout=15,
                    )
                except (OSError, subprocess.SubprocessError):
                    break
                if proc.returncode == 0 and out_path.is_file():
                    try:
                        out = out_path.read_bytes()
                    except OSError:
                        continue
                    if 0 < len(out) <= max_bytes and sniff_image_bytes(out) == "image/jpeg":
                        return out, ".jpg", "image/jpeg"
    return None


def normalize_relative_screenshot_path(raw: Any, *, max_len: int = 300) -> str | None:
    """Normalize a relative screenshot path (collapsing `.` segments); return None if invalid."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or "\x00" in s or "\\" in s or len(s) > max_len:
        return None
    if s.startswith("/") or s.startswith("~"):
        return None
    parts = s.split("/")
    if any(p in ("", "..") for p in parts):
        return None
    norm = [p for p in parts if p != "."]
    if not norm:
        return None
    return "/".join(norm)


def stage_relay_media(
    state_root: str | Path,
    relay_id: str,
    descriptors: Iterable[dict[str, Any]],
    *,
    max_count: int = MAX_RELAY_MEDIA_COUNT,
    max_bytes: int = MAX_RELAY_MEDIA_BYTES,
    target_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Stage up to `max_count` verification images (≤ `max_bytes` each) into `callbacks/relay_media/<relay_id>/`."""
    dest_dir = Path(target_dir) if target_dir is not None else relay_media_dir_for(state_root, relay_id)
    staged: list[dict[str, Any]] = []
    skipped: list[str] = []
    seen_hashes: set[str] = set()

    for idx, desc in enumerate(descriptors or ()):
        if not isinstance(desc, dict):
            continue
        raw_name = str(desc.get("name") or f"image-{idx + 1}")
        if str(desc.get("role") or "input").strip().lower() != "verification":
            skipped.append(f"{raw_name}: skipped (role is not verification)")
            continue
        if len(staged) >= max_count:
            skipped.append(f"{raw_name}: skipped (exceeds relay limit of {max_count} images)")
            continue
        src = resolve_media_file(state_root, desc, max_bytes=MAX_CALLBACK_MEDIA_BYTES)
        if src is None:
            skipped.append(f"{raw_name}: skipped (file missing or failed validation)")
            continue
        read_res = _read_verified_image_bytes(src, MAX_CALLBACK_MEDIA_BYTES)
        if read_res is None:
            skipped.append(f"{raw_name}: skipped (unreadable or failed image validation)")
            continue
        raw_data, _mime = read_res
        compressed = _compress_image_to_limit(src, raw_data, max_bytes)
        if compressed is None:
            skipped.append(f"{raw_name}: skipped (exceeds {max_bytes} bytes and could not be compressed)")
            continue
        out_bytes, out_ext, out_mime = compressed
        digest = hashlib.sha256(out_bytes).hexdigest()
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        stem = os.path.splitext(sanitize_filename(raw_name))[0]
        out_name = f"{stem}{out_ext}"
        if not _is_safe_basename(out_name):
            out_name = f"verify-{len(staged) + 1}{out_ext}"
        _ensure_private_dir(dest_dir.parent.parent)
        _ensure_private_dir(dest_dir.parent)
        _ensure_private_dir(dest_dir)
        target = dest_dir / out_name
        if target.exists() and not target.is_symlink():
            existing_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            if existing_hash != digest:
                out_name = f"{stem[:64]}-{digest[:8]}{out_ext}"
                target = dest_dir / out_name
        _write_atomic_bytes(target, out_bytes)
        staged_desc: dict[str, Any] = {
            "item_ref": desc.get("item_ref") or "",
            "name": out_name,
            "sha256": digest,
            "mime": out_mime,
            "bytes": len(out_bytes),
            "role": "verification",
            "alt": str(desc.get("alt") or "Verification screenshot").strip()[:160],
        }
        staged.append(staged_desc)
    return staged, skipped
