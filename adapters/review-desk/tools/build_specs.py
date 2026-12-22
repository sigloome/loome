#!/usr/bin/env python3
"""Build specs.json (features, acceptance cases, shared rules) from PRD Markdown.

Supports two input modes producing the same output shape (`window.PRD_DATA` /
`data/specs.json`, documented in prd/README.md):

1. Fictional sample mode (default, committed to git):
   python3 tools/build_specs.py
   python3 tools/build_specs.py --src prd/sample --out data/specs.json

2. Real PRD Markdown mode (structured multi-book / single-doc format, git-ignored):
   python3 tools/build_specs.py --edu-dir local/prd/edu --out local/specs.json
   python3 tools/build_specs.py --edu-dir local/prd/edu --com-md local/prd/com.md \
     --asset-out local/prd/img --out local/specs.json --strict

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
SPEC_HEADING = re.compile(r"^# ([A-Z]+[0-9]*-[0-9]+[A-Z]?)\s+(.+?)\s*$")
META_LINE = re.compile(r"^(type|key|before|after):\s*(.*)$")
SECTION_TITLES = {"rules": "业务规则"}

# Patterns and constants for structured multi-book / single-doc PRD Markdown.
PRD_ID_RE = r"[A-Z]{2,3}\d?-\d{2}[A-Z]?"
PRD_INLINE_PAT = re.compile(
    r"`([^`]+)`"
    r"|!\[([^\]]*)\]\(([^)]+)\)"
    r"|\[([^\]]+)\]\(([^)]+)\)"
    r"|\*\*(.+?)\*\*"
    r"|(?<![*\w])\*([^*\n]+?)\*(?!\*)"
)
SAFE_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"})
PROTECTED_REPO_DIRS = frozenset({
    ".git", ".agents", ".claude", "data", "e2e", "overlay", "prd", "shell", "stub", "tests", "tools",
})
COM_BOOK_IDS = {3: "SC1", 4: "SC2", 5: "ZX", 6: "GK", 7: "CW1", 8: "CW2", 9: "CW3", 10: "JT"}
COM_SURF = {
    "管理后台": "admin",
    "移动端 App": "app",
    "课程版教务 App": "app",
    "课程版教务": "app",
    "小程序": "mini",
}
SURF_TITLE = {"admin": "管理后台", "app": "移动端 App", "mini": "小程序"}
DEFAULT_EDU_SOURCE = "教务 PRD（Markdown 分册）"
DEFAULT_COM_SOURCE = "示例商城与账务 PRD（Markdown）"


class SourceError(Exception):
    pass


def load_surfaces() -> dict[str, str]:
    data = json.loads((ROOT / "data" / "surfaces.json").read_text(encoding="utf-8"))
    return {s["id"]: s["title"] for s in data["surfaces"]}


# ---------------------------------------------------------------- Sample format
def inline(text: str, src_url: str) -> str:
    """Escape, then apply the small inline Markdown subset (bold, images)."""
    out = html.escape(text, quote=True)
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", out)

    def image(m: re.Match) -> str:
        cap, path = m.group(1), m.group(2)
        if not re.match(r"^[\w./-]+$", path) or ".." in path:
            raise SourceError(f"image path not allowed: {path}")
        return f'<figure><img src="{src_url}/{path}" alt="{cap}"><figcaption>{cap}</figcaption></figure>'

    return re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", image, out)


def to_html(lines: list[str], src_url: str) -> str:
    """Minimal Markdown to HTML: paragraphs, '-' lists, '###' subheadings, images."""
    parts: list[str] = []
    para: list[str] = []
    items: list[str] = []

    def flush() -> None:
        if para:
            parts.append("<p>" + " ".join(inline(x, src_url) for x in para) + "</p>")
            para.clear()
        if items:
            parts.append("<ul>" + "".join(f"<li>{inline(x, src_url)}</li>" for x in items) + "</ul>")
            items.clear()

    for raw in lines:
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("### "):
            flush()
            parts.append(f"<h6>{inline(line[4:], src_url)}</h6>")
        elif line.startswith("- "):
            if para:
                flush()
            items.append(line[2:])
        else:
            if items:
                flush()
            para.append(line)
    flush()
    return "".join(parts)


def to_text(lines: list[str]) -> str:
    return "\n".join(x.rstrip() for x in lines).strip()


def parse_table(lines: list[str], spec_id: str) -> list[dict]:
    rows = [x.strip() for x in lines if x.strip().startswith("|")]
    tests = []
    for row in rows[2:]:  # header and separator
        cells = [c.strip() for c in row.strip("|").split("|")]
        if len(cells) < 4:
            raise SourceError(f"{spec_id}: test row needs at least 4 cells: {row}")
        tests.append({
            "id": cells[0], "spec": spec_id, "data": cells[1], "op": cells[2],
            "expect": cells[3], "status": (cells[4] if len(cells) > 4 and cells[4] else "待执行"),
        })
    return tests


def split_h2(lines: list[str]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    head: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    for line in lines:
        if line.startswith("## "):
            blocks.append((line[3:].strip(), []))
        elif blocks:
            blocks[-1][1].append(line)
        else:
            head.append(line)
    return head, blocks


def parse_book(path: Path, surfaces: dict[str, str], src_url: str) -> tuple[dict, list[dict]]:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        raise SourceError(f"{path.name}: missing front matter")
    meta = dict(
        (k.strip(), v.strip()) for k, v in (l.split(":", 1) for l in m.group(1).splitlines() if ":" in l)
    )
    for k in ("book", "title", "prd"):
        if not meta.get(k):
            raise SourceError(f"{path.name}: front matter needs '{k}'")
    body = text[m.end():].splitlines()

    # Split on top-level headings.
    chunks: list[tuple[str, list[str]]] = []
    for line in body:
        if line.startswith("# "):
            chunks.append((line, []))
        elif chunks:
            chunks[-1][1].append(line)

    book = {"id": meta["book"], "title": meta["title"], "prd": meta["prd"],
            "source": meta.get("source", ""), "specs": [], "shared": "", "flow": {}}
    specs: list[dict] = []
    for heading, lines in chunks:
        title = heading[2:].strip()
        if title == "本册共用":
            book["shared"] = to_html(lines, src_url)
            continue
        if title == "操作流程":
            _, blocks = split_h2(lines)
            for key, blk in blocks:
                if key not in surfaces:
                    raise SourceError(f"{path.name}: unknown surface '{key}' in 操作流程")
                book["flow"][key] = to_html(blk, src_url)
            continue
        sm = SPEC_HEADING.match(heading)
        if not sm:
            raise SourceError(f"{path.name}: unexpected heading: {heading}")
        spec_id, name = sm.group(1), sm.group(2)
        head, blocks = split_h2(lines)
        fields = {}
        for line in head:
            mm = META_LINE.match(line.strip())
            if mm:
                fields[mm.group(1)] = mm.group(2).strip()
        spec = {
            "id": spec_id, "name": name, "type": fields.get("type", "修改"), "book": book["id"],
            "before": fields.get("before", ""), "after": fields.get("after", ""),
            "key": fields.get("key", "false").lower() in ("true", "yes", "是", "1"),
            "sections": [], "tests": [],
        }
        for key, blk in blocks:
            if key == "验收用例":
                spec["tests"] = parse_table(blk, spec_id)
            elif key == "业务规则":
                spec["sections"].append({"key": "rules", "title": SECTION_TITLES["rules"],
                                         "html": to_html(blk, src_url), "text": to_text(blk)})
            elif key in surfaces:
                spec["sections"].append({"key": key, "title": surfaces[key],
                                         "html": to_html(blk, src_url), "text": to_text(blk)})
            else:
                raise SourceError(f"{path.name}: {spec_id}: unknown section '{key}'")
        book["specs"].append(spec_id)
        specs.append(spec)
    return book, specs


def build(src: Path) -> dict:
    """Build specs from the fictional sample directory format (prds.json + *.md)."""
    surfaces = load_surfaces()
    try:
        rel = src.resolve().relative_to(ROOT)
    except ValueError as e:
        raise SourceError(f"--src must be inside the repository: {src}") from e
    src_url = "/" + rel.as_posix()
    prds = json.loads((src / "prds.json").read_text(encoding="utf-8"))
    books, all_specs = [], {}
    for path in sorted(src.glob("*.md")):
        if path.name.upper() == "README.MD":
            continue
        book, specs = parse_book(path, surfaces, src_url)
        if book["prd"] not in prds:
            raise SourceError(f"{path.name}: prd '{book['prd']}' not in prds.json")
        books.append(book)
        for s in specs:
            if s["id"] in all_specs:
                raise SourceError(f"duplicate feature id {s['id']}")
            all_specs[s["id"]] = s
    return {"generated": date.today().isoformat(), "prds": prds, "books": books, "specs": all_specs}


# ---------------------------------------------------------------- Structured PRD format
class ImageManager:
    """Copy or resize safe local PRD images into a dedicated asset directory."""

    def __init__(
        self,
        asset_out: Path | None,
        asset_url: str,
        *,
        allowed_roots: tuple[Path, ...] = (),
        use_sips: bool = True,
    ) -> None:
        self.asset_out = asset_out
        self.asset_url = asset_url.rstrip("/")
        self.allowed_roots = tuple(r.resolve() for r in allowed_roots)
        self.use_sips = use_sips and (shutil.which("sips") is not None)
        self.copied: dict[str, str] = {}
        self.issues: list[str] = []

    def _within_allowed_roots(self, candidate: Path) -> bool:
        if not self.allowed_roots:
            return True
        return any(candidate == root or root in candidate.parents for root in self.allowed_roots)

    def take_rel(self, base: Path, raw_ref: str, group: str) -> str | None:
        href = unquote(raw_ref.strip())
        if not href:
            return None
        if href.startswith(("http://", "https://")):
            return None
        if href.startswith("//") or Path(href).is_absolute():
            self.issues.append(f"disallowed absolute image path: {raw_ref}")
            return None
        src = (base / href).resolve()
        if not self._within_allowed_roots(src):
            self.issues.append(f"image path outside allowed PRD root: {raw_ref}")
            return None
        if not src.is_file():
            self.issues.append(f"missing image: {src}")
            return None
        suffix = src.suffix.lower()
        if suffix not in SAFE_IMAGE_EXTS:
            self.issues.append(f"disallowed image extension ({suffix or 'none'}): {raw_ref}")
            return None
        key = str(src)
        if key not in self.copied:
            digest = hashlib.md5(src.read_bytes()).hexdigest()[:8]
            out_name = f"{group}-{digest}{suffix}"
            if self.asset_out is not None:
                self.asset_out.mkdir(parents=True, exist_ok=True)
                converted = False
                if self.use_sips:
                    jpg_name = f"{group}-{digest}.jpg"
                    try:
                        res = subprocess.run(
                            ["sips", "-s", "format", "jpeg", "-s", "formatOptions", "75",
                             "-Z", "1400", str(src), "--out", str(self.asset_out / jpg_name)],
                            capture_output=True,
                        )
                        if res.returncode == 0 and (self.asset_out / jpg_name).is_file():
                            out_name = jpg_name
                            converted = True
                    except OSError:
                        # Fall back to direct file copy when sips is absent or fails to spawn.
                        self.use_sips = False
                if not converted:
                    shutil.copyfile(src, self.asset_out / out_name)
            self.copied[key] = f"{self.asset_url}/{out_name}" if self.asset_url else out_name
        return self.copied[key]


def _esc(s: str) -> str:
    return html.escape(s, quote=True)


def render_prd_inline(s: str, base: Path, group: str, images: ImageManager) -> str:
    out: list[str] = []
    pos = 0
    for m in PRD_INLINE_PAT.finditer(s):
        out.append(_esc(s[pos:m.start()]))
        if m.group(1) is not None:
            out.append("<code>" + _esc(m.group(1)) + "</code>")
        elif m.group(3) is not None:
            raw_ref = m.group(3).strip()
            cap = _esc(m.group(2))
            if raw_ref.startswith(("http://", "https://")):
                label = cap or _esc(raw_ref)
                out.append(f'<a href="{_esc(raw_ref)}" target="_blank" rel="noopener">[外链图片] {label}</a>')
            else:
                src_url = images.take_rel(base, raw_ref, group)
                if src_url:
                    out.append(
                        f'<figure><img src="{_esc(src_url)}" alt="{cap}" loading="lazy">'
                        f"<figcaption>{cap}</figcaption></figure>"
                    )
        elif m.group(5) is not None:
            href = m.group(5).strip()
            if href.startswith(("http://", "https://")):
                out.append(f'<a href="{_esc(href)}" target="_blank" rel="noopener">{_esc(m.group(4))}</a>')
            else:
                out.append(_esc(m.group(4)))
        elif m.group(6) is not None:
            out.append("<strong>" + render_prd_inline(m.group(6), base, group, images) + "</strong>")
        else:
            out.append("<em>" + _esc(m.group(7)) + "</em>")
        pos = m.end()
    out.append(_esc(s[pos:]))
    return "".join(out)


def render_prd_markdown(lines: list[str], base: Path, group: str, images: ImageManager) -> str:
    """Render the PRD Markdown subset: paragraphs, lists, tables, images, subheadings."""
    parts: list[str] = []
    i = 0
    norm = [line.rstrip() for line in lines]
    while i < len(norm):
        line = norm[i]
        if not line.strip():
            i += 1
            continue
        if line.startswith("|"):
            rows: list[list[str]] = []
            while i < len(norm) and norm[i].startswith("|"):
                cells = [c.strip() for c in norm[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                thead = "".join(f"<th>{render_prd_inline(c, base, group, images)}</th>" for c in rows[0])
                tbody = "".join(
                    "<tr>" + "".join(f"<td>{render_prd_inline(c, base, group, images)}</td>" for c in r) + "</tr>"
                    for r in rows[1:]
                )
                parts.append(f'<div class="tw"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div>')
            continue
        if re.match(r"\s*[-*] ", line):
            items: list[str] = []
            while i < len(norm) and re.match(r"\s*[-*] ", norm[i]):
                items.append(re.sub(r"^\s*[-*] ", "", norm[i]))
                i += 1
            parts.append("<ul>" + "".join(f"<li>{render_prd_inline(t, base, group, images)}</li>" for t in items) + "</ul>")
            continue
        if re.match(r"\d+\. ", line):
            items = []
            while i < len(norm) and re.match(r"\d+\. ", norm[i]):
                items.append(re.sub(r"^\d+\. ", "", norm[i]))
                i += 1
            parts.append("<ol>" + "".join(f"<li>{render_prd_inline(t, base, group, images)}</li>" for t in items) + "</ol>")
            continue
        hm = re.match(r"(#{2,6}) (.*)", line)
        if hm:
            parts.append(f"<h6>{render_prd_inline(hm.group(2), base, group, images)}</h6>")
            i += 1
            continue
        cls = ""
        if re.match(r"\*\*(研发核验|待核定|待确认)[：:]", line):
            cls = ' class="pending"'
        elif re.fullmatch(r"\*[^*].*\*", line.strip()):
            cls = ' class="note"'
        parts.append(f"<p{cls}>{render_prd_inline(line.strip(), base, group, images)}</p>")
        i += 1
    return "".join(parts)


def _plain_prd(lines: list[str]) -> str:
    t = "\n".join(lines)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    return re.sub(r"[*`]", "", t).strip()


def _split_by(lines: list[str], level: int) -> list[tuple[str | None, list[str]]]:
    prefix = "#" * level + " "
    out: list[tuple[str | None, list[str]]] = []
    cur: list[str] = []
    title: str | None = None
    for line in lines:
        if line.startswith(prefix):
            out.append((title, cur))
            title = line[len(prefix):].strip()
            cur = []
        else:
            cur.append(line)
    out.append((title, cur))
    return out


def _table_rows(lines: list[str]) -> list[list[str]]:
    rows: list[list[str]] = []
    for line in lines:
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                rows.append(cells)
    return rows


def _ids_in(title: str | None) -> list[str]:
    return re.findall(PRD_ID_RE, title or "")


def _parse_prd_overview(lines: list[str]) -> dict[str, dict]:
    rows = _table_rows(lines)
    out: dict[str, dict] = {}
    if not rows:
        return out
    head = rows[0]
    for r in rows[1:]:
        if not r or not re.fullmatch(PRD_ID_RE, r[0]):
            continue
        d = dict(zip(head, r))
        out[r[0]] = {
            "name": d.get("功能点", ""),
            "type": d.get("类型", ""),
            "before": d.get("原来的功能", ""),
            "after": d.get("本次要求", ""),
        }
    return out


def _parse_prd_tests(lines: list[str]) -> list[dict]:
    """Parse acceptance cases into plain text (shell.js escapes test fields)."""
    rows = _table_rows(lines)
    out: list[dict] = []
    if not rows:
        return out
    head = rows[0]
    for r in rows[1:]:
        if not r:
            continue
        m = re.match(rf"({PRD_ID_RE})-T\d+[A-Z]?", r[0])
        if not m:
            continue
        d = dict(zip(head, r))
        out.append({
            "id": r[0],
            "spec": m.group(1),
            "data": _plain_prd([d.get("数据与前提", "")]),
            "op": _plain_prd([d.get("操作", "")]),
            "expect": _plain_prd([d.get("预期结果", "")]),
            "status": d.get("状态", "待执行") or "待执行",
        })
    return out


def build_edu(
    edu_dir: Path,
    images: ImageManager,
    *,
    source_prefix: str = "教务 PRD",
) -> tuple[list[dict], dict[str, dict], list[str]]:
    """Parse structured multi-book PRD folder (`0*.md`)."""
    books: list[dict] = []
    specs: dict[str, dict] = {}
    warnings: list[str] = []
    md_files = sorted(edu_dir.glob("0*.md"))
    if not md_files:
        raise SourceError(f"no 0*.md books found in {edu_dir}")

    for md in md_files:
        base = md.parent
        text = md.read_text(encoding="utf-8").splitlines()
        title = next((l.lstrip("# ").strip() for l in text if l.startswith("# ")), md.stem)
        group = "edu" + md.name[:2]
        chapters = [(t, b) for t, b in _split_by(text, 2) if t]

        def ch_by(prefix: str, keyword: str = "") -> list[str]:
            for t, b in chapters:
                if t.startswith(prefix) or (keyword and keyword in t):
                    return b
            return []

        ov = _parse_prd_overview(ch_by("1.", "功能总览"))
        if not ov:
            warnings.append(f"{md.name}: no overview features parsed (expected IDs like BJ-01)")
            continue
        first_id = next(iter(ov))
        book_id = first_id.split("-", 1)[0]

        # Section 2: 2.1..2.4 are shared rules; 2.5 splits by #### <ID>.
        shared: list[str] = []
        rules: dict[str, list[str]] = {}
        for t, b in _split_by(ch_by("2.", "共用业务规则"), 3):
            if t is None:
                continue
            if re.match(r"2\.5\b", t):
                for st, sb in _split_by(b, 4):
                    for sid in _ids_in(st):
                        rules.setdefault(sid, []).extend(sb)
            else:
                shared += ["#### " + t] + b

        def parse_surface(lines: list[str]) -> tuple[list[str], dict[str, list[str]]]:
            flow: list[str] = []
            per: dict[str, list[str]] = {}
            for t, b in _split_by(lines, 3):
                if t is None:
                    continue
                pre, *rest = _split_by(b, 4)
                flow += pre[1]
                for st, sb in rest:
                    for sid in _ids_in(st):
                        per.setdefault(sid, []).extend(sb)
            return flow, per

        admin_flow, admin = parse_surface(ch_by("3.", "管理后台"))
        app_flow, app = parse_surface(ch_by("4.", "移动端") or ch_by("4.", "课程版教务"))
        mini_lines = next((b for t, b in chapters if "小程序" in t), [])
        mini_flow, mini = parse_surface(mini_lines)
        tests_lines = next((b for t, b in chapters if "验收要点" in t), ch_by("5."))
        tests = _parse_prd_tests(tests_lines)

        for sid, o in ov.items():
            if sid in specs:
                raise SourceError(f"duplicate feature id {sid} in {md.name}")
            secs: list[dict] = []
            if sid in rules:
                secs.append({"key": "rules", "title": "业务规则",
                             "html": render_prd_markdown(rules[sid], base, group, images),
                             "text": _plain_prd(rules[sid])})
            if sid in admin:
                secs.append({"key": "admin", "title": SURF_TITLE["admin"],
                             "html": render_prd_markdown(admin[sid], base, group, images),
                             "text": _plain_prd(admin[sid])})
            if sid in app:
                secs.append({"key": "app", "title": SURF_TITLE["app"],
                             "html": render_prd_markdown(app[sid], base, group, images),
                             "text": _plain_prd(app[sid])})
            if sid in mini:
                secs.append({"key": "mini", "title": SURF_TITLE["mini"],
                             "html": render_prd_markdown(mini[sid], base, group, images),
                             "text": _plain_prd(mini[sid])})
            body_text = " ".join(x["text"] for x in secs)
            is_key = (o.get("type") == "新增") or ("待核定" in body_text)
            spec_tests = [t for t in tests if t["spec"] == sid]
            if not secs or not spec_tests:
                warnings.append(f"{sid}: sections={[x['key'] for x in secs]} tests={len(spec_tests)}")
            specs[sid] = dict(o, id=sid, book=book_id, sections=secs, key=is_key, tests=spec_tests)

        flow_map = {
            "admin": render_prd_markdown(admin_flow, base, group, images),
            "app": render_prd_markdown(app_flow, base, group, images),
        }
        if any(x.strip() for x in mini_flow):
            flow_map["mini"] = render_prd_markdown(mini_flow, base, group, images)
        books.append({
            "id": book_id,
            "title": title,
            "prd": "edu",
            "source": f"{source_prefix} · {md.stem}",
            "specs": list(ov),
            "shared": render_prd_markdown(shared, base, group, images),
            "flow": flow_map,
        })
    return books, specs, warnings


def build_com(
    com_md: Path,
    images: ImageManager,
    *,
    source_prefix: str = "示例商城与账务 PRD",
) -> tuple[list[dict], dict[str, dict], list[str]]:
    """Parse structured single-document Commerce & Finance PRD Markdown."""
    if not com_md.is_file():
        raise SourceError(f"commerce PRD file not found: {com_md}")
    base = com_md.parent
    text = com_md.read_text(encoding="utf-8").splitlines()
    group = "com"
    books: list[dict] = []
    specs: dict[str, dict] = {}
    warnings: list[str] = []
    shared: list[str] = []

    for t, b in _split_by(text, 2):
        if not t:
            continue
        m = re.match(r"(\d+)\. (.*)", t)
        if not m:
            continue
        n, ctitle = int(m.group(1)), m.group(2)
        if n == 2:
            shared = b
            continue
        if n not in COM_BOOK_IDS:
            continue
        intro, *subs = _split_by(b, 3)
        ov: dict[str, dict] = {}
        tests: list[dict] = []
        flows: dict[str, list[str]] = {}
        per: dict[str, dict[str, list[str]]] = {}
        other: list[str] = []
        for st, sb in subs:
            if st == "功能总览":
                ov = _parse_prd_overview(sb)
            elif st == "验收要点":
                tests = _parse_prd_tests(sb)
            elif st in COM_SURF:
                key = COM_SURF[st]
                pre, *rest = _split_by(sb, 4)
                flows[key] = pre[1]
                for ht, hb in rest:
                    for sid in _ids_in(ht):
                        per.setdefault(sid, {}).setdefault(key, []).extend(hb)
            elif st is not None:
                other += ["#### " + st] + sb

        bid = COM_BOOK_IDS[n]
        for sid, o in ov.items():
            if sid in specs:
                raise SourceError(f"duplicate feature id {sid} in {com_md.name}")
            secs: list[dict] = []
            for key in ("admin", "app", "mini"):
                body = per.get(sid, {}).get(key)
                if body:
                    secs.append({"key": key, "title": SURF_TITLE[key],
                                 "html": render_prd_markdown(body, base, group, images),
                                 "text": _plain_prd(body)})
            if other and not secs:
                secs.append({"key": "rules", "title": "衔接要求",
                             "html": render_prd_markdown(other, base, group, images),
                             "text": _plain_prd(other)})
            body_text = " ".join(x["text"] for x in secs)
            is_key = (o.get("type") == "新增") or ("待核定" in body_text)
            spec_tests = [t for t in tests if t["spec"] == sid]
            if not secs or not spec_tests:
                warnings.append(f"{sid}: sections={[x['key'] for x in secs]} tests={len(spec_tests)}")
            specs[sid] = dict(o, id=sid, book=bid, sections=secs, key=is_key, tests=spec_tests)

        books.append({
            "id": bid,
            "title": ctitle,
            "prd": "com",
            "source": f"{source_prefix} · 第 {n} 章",
            "specs": list(ov),
            "intro": render_prd_markdown(intro[1], base, group, images),
            "flow": {k: render_prd_markdown(v, base, group, images) for k, v in flows.items() if any(x.strip() for x in v)},
        })

    shared_html = render_prd_markdown(shared, base, group, images)
    for bk in books:
        bk["shared"] = shared_html
    return books, specs, warnings


def _guard_clean_asset_dir(
    asset_out: Path,
    protected: list[Path],
    out_parent: Path | None = None,
) -> None:
    resolved = asset_out.resolve()
    repo_root = ROOT.resolve()
    home = Path.home().resolve()
    if (
        resolved == repo_root
        or resolved in repo_root.parents
        or resolved == resolved.parent
        or resolved == home
        or (out_parent is not None and resolved == out_parent.resolve())
    ):
        raise SourceError(f"refusing to clean unsafe --asset-out: {asset_out}")
    for dname in PROTECTED_REPO_DIRS:
        repo_dir = (repo_root / dname).resolve()
        if resolved == repo_dir or resolved in repo_dir.parents or repo_dir in resolved.parents:
            raise SourceError(f"refusing to clean protected repo directory: {asset_out}")
    local_root = (repo_root / "local").resolve()
    if resolved == local_root:
        raise SourceError(f"refusing to clean top-level local/ directory: {asset_out}")
    for p in protected:
        pr = p.resolve()
        if resolved == pr or resolved in pr.parents:
            raise SourceError(f"refusing to clean --asset-out overlapping source path: {asset_out}")
    if resolved.exists():
        for entry in resolved.rglob("*"):
            if entry.name.startswith("."):
                raise SourceError(f"refusing to clean --asset-out containing hidden entry: {entry}")
            if entry.is_file() and entry.suffix.lower() not in SAFE_IMAGE_EXTS:
                raise SourceError(f"refusing to clean --asset-out containing non-image file: {entry}")


def build_real_prds(
    *,
    edu_dir: Path | None = None,
    com_md: Path | None = None,
    asset_out: Path | None = None,
    asset_url: str = "",
    asset_roots: tuple[Path, ...] | None = None,
    out_parent: Path | None = None,
    clean_assets: bool = False,
    strict: bool = False,
    edu_source: str = DEFAULT_EDU_SOURCE,
    com_source: str = DEFAULT_COM_SOURCE,
    use_sips: bool = True,
) -> tuple[dict, list[str], int]:
    """Build combined specs dict from Edu book folder and/or Commerce Markdown."""
    if edu_dir is None and com_md is None:
        raise SourceError("provide at least one of --edu-dir or --com-md")
    protected = [p for p in (edu_dir, com_md.parent if com_md else None) if p is not None]
    if clean_assets and asset_out is not None:
        _guard_clean_asset_dir(asset_out, protected, out_parent=out_parent)
        if asset_out.exists():
            shutil.rmtree(asset_out)

    if asset_roots is None:
        roots: list[Path] = []
        if edu_dir is not None:
            # Edu books typically live in <domain>/PRD分册/ and link ../原型图/*.png.
            roots.append(edu_dir.resolve().parent)
        if com_md is not None:
            roots.append(com_md.resolve().parent)
        resolved_roots = tuple(roots)
    else:
        resolved_roots = tuple(r.resolve() for r in asset_roots)

    images = ImageManager(asset_out, asset_url, allowed_roots=resolved_roots, use_sips=use_sips)
    books: list[dict] = []
    specs: dict[str, dict] = {}
    prds: dict[str, dict] = {}
    warnings: list[str] = []

    if edu_dir is not None:
        eb, es, ew = build_edu(edu_dir, images, source_prefix=edu_source)
        books.extend(eb)
        specs.update(es)
        warnings.extend(ew)
        prds["edu"] = {"title": "教务", "source": edu_source}

    if com_md is not None:
        cb, cs, cw = build_com(com_md, images, source_prefix=com_source)
        for sid in cs:
            if sid in specs:
                raise SourceError(f"duplicate feature id {sid} across edu and com PRDs")
        books.extend(cb)
        specs.update(cs)
        warnings.extend(cw)
        prds["com"] = {"title": "商城与财务", "source": com_source}

    warnings.extend(images.issues)

    if strict and warnings:
        raise SourceError("strict mode failed:\n  " + "\n  ".join(warnings))

    data = {
        "generated": date.today().isoformat(),
        "prds": prds,
        "books": books,
        "specs": specs,
    }
    return data, warnings, len(images.copied)


def _default_asset_url(asset_out: Path) -> str:
    try:
        rel = asset_out.resolve().relative_to(ROOT.resolve())
        return "/" + rel.as_posix()
    except ValueError:
        return "assets/prd"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--src", default=str(ROOT / "prd" / "sample"),
                    help="sample PRD folder (prds.json + *.md) or Edu PRD folder (0*.md)")
    ap.add_argument("--edu-dir", default=None, help="real Edu PRD book folder containing 0*.md")
    ap.add_argument("--com-md", default=None, help="real Commerce & Finance single-doc Markdown")
    ap.add_argument("--out", default=str(ROOT / "data" / "specs.json"),
                    help="output path (default: data/specs.json)")
    ap.add_argument("--asset-out", default=None,
                    help="dedicated output dir for copied/resized PRD images (default: <out dir>/prd/img)")
    ap.add_argument("--asset-url", default=None,
                    help="URL prefix written into <img src> (default: repo-relative path or assets/prd)")
    ap.add_argument("--asset-root", action="append", default=None,
                    help="allowed root directory for referenced PRD images (repeatable)")
    ap.add_argument("--clean-assets", action="store_true",
                    help="clean --asset-out before writing (refuses dirs containing non-image files)")
    ap.add_argument("--js", action="store_true",
                    help="emit legacy `window.PRD_DATA = ...;` JS instead of JSON")
    ap.add_argument("--strict", action="store_true",
                    help="fail if any feature lacks sections/tests or any referenced image is missing")
    ap.add_argument("--edu-source", default=DEFAULT_EDU_SOURCE, help="source label for edu PRD")
    ap.add_argument("--com-source", default=DEFAULT_COM_SOURCE, help="source label for commerce PRD")
    args = ap.parse_args(argv)

    out = Path(args.out)
    warnings: list[str] = []
    image_count = 0

    try:
        edu_dir = Path(args.edu_dir).expanduser() if args.edu_dir else None
        com_md = Path(args.com_md).expanduser() if args.com_md else None
        src = Path(args.src).expanduser()

        # Auto-detect Edu 0*.md directory when passed via --src without prds.json.
        if edu_dir is None and com_md is None and not (src / "prds.json").is_file() and list(src.glob("0*.md")):
            edu_dir = src

        if edu_dir is not None or com_md is not None:
            asset_out = Path(args.asset_out).expanduser() if args.asset_out else out.parent / "prd" / "img"
            asset_url = args.asset_url if args.asset_url is not None else _default_asset_url(asset_out)
            asset_roots = tuple(Path(r).expanduser() for r in args.asset_root) if args.asset_root else None
            data, warnings, image_count = build_real_prds(
                edu_dir=edu_dir,
                com_md=com_md,
                asset_out=asset_out,
                asset_url=asset_url,
                asset_roots=asset_roots,
                out_parent=out.parent,
                clean_assets=args.clean_assets,
                strict=args.strict,
                edu_source=args.edu_source,
                com_source=args.com_source,
            )
        else:
            data = build(src)
    except SourceError as e:
        print(f"build_specs: {e}", file=sys.stderr)
        return 1

    if not args.js:
        # Keep the old date when nothing else changed, so rebuilding is a no-op.
        try:
            old = json.loads(out.read_text(encoding="utf-8"))
            if {**old, "generated": None} == {**data, "generated": None}:
                data["generated"] = old["generated"]
        except (OSError, ValueError, KeyError):
            pass

    out.parent.mkdir(parents=True, exist_ok=True)
    if args.js:
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        out.write_text(
            "/* Generated by tools/build_specs.py from PRD Markdown; do not hand-edit */\n"
            "window.PRD_DATA = " + payload + ";\n",
            encoding="utf-8",
        )
    else:
        out.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    for w in warnings:
        print(f"build_specs: warning: {w}", file=sys.stderr)
    extra = f", {image_count} images" if image_count else ""
    print(f"build_specs: {len(data['books'])} books, {len(data['specs'])} features{extra} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
