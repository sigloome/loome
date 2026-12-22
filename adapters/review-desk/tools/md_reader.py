#!/usr/bin/env python3
"""Render one or more Markdown files into a standalone local HTML reading view.

Achieves the reading-view experience (TOC, GFM tables, task lists, code blocks,
math blocks, local images, and multi-document switching) using Python standard
library only — no external packages, no CDN fetches, and source files are never
modified. Output defaults to git-ignored `local/reader/<slug>/index.html`.

Usage:
    python3 tools/md_reader.py /path/to/doc.md --title "文档阅读"
    python3 tools/md_reader.py a.md b.md --collection release-notes --title "发布资料"
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_ROOT = ROOT / "local" / "reader"
ALLOWED_IMG_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
MAX_IMG_BYTES = 10 * 1024 * 1024  # 10 MiB

INLINE_PAT = re.compile(
    r"`([^`]+)`"
    r"|!\[([^\]]*)\]\(([^)\s]+)\)"
    r"|\[([^\]]+)\]\(([^)\s]+)\)"
    r"|\*\*(.+?)\*\*"
    r"|~~(.+?)~~"
    r"|(?<![*\w])\*([^*\n]+?)\*(?!\*)"
    r"|(?<!\\)\$([^$\n]+?)\$"
)


class ReaderError(Exception):
    pass


def _slugify(value: str, fallback: str = "reading") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip()).strip("-_")
    return cleaned.lower() or fallback


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


class AssetCollector:
    """Copy local images (<= 10 MiB, inside source dir subtree) into assets/."""

    def __init__(self, asset_dir: Path) -> None:
        self.asset_dir = asset_dir
        self.copied: dict[str, str] = {}
        self.warnings: list[str] = []

    def resolve_image(self, raw_path: str, doc_path: Path) -> str | None:
        href = unquote(raw_path.strip())
        if href.startswith(("http://", "https://")):
            return None  # Remote images are rendered as links to avoid external fetches.
        base_dir = doc_path.parent.resolve()
        candidate = (base_dir / href).resolve()
        if base_dir not in candidate.parents and candidate != base_dir:
            self.warnings.append(f"{doc_path.name}: skipped image outside document dir: {raw_path}")
            return None
        if not candidate.is_file():
            self.warnings.append(f"{doc_path.name}: image not found: {raw_path}")
            return None
        ext = candidate.suffix.lower()
        if ext not in ALLOWED_IMG_EXTS:
            self.warnings.append(f"{doc_path.name}: unsupported image type ({ext}): {raw_path}")
            return None
        size = candidate.stat().st_size
        if size > MAX_IMG_BYTES:
            self.warnings.append(f"{doc_path.name}: image exceeds 10 MiB limit: {raw_path}")
            return None
        key = str(candidate)
        if key not in self.copied:
            digest = hashlib.md5(candidate.read_bytes()).hexdigest()[:10]
            name = f"{digest}{ext}"
            self.asset_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(candidate, self.asset_dir / name)
            self.copied[key] = f"assets/{name}"
        return self.copied[key]


def render_inline(
    text: str,
    doc_path: Path,
    assets: AssetCollector,
    doc_id_by_path: dict[Path, str],
    stats: dict[str, int],
) -> str:
    parts: list[str] = []
    pos = 0
    for m in INLINE_PAT.finditer(text):
        parts.append(_esc(text[pos:m.start()]))
        if m.group(1) is not None:
            parts.append(f"<code>{_esc(m.group(1))}</code>")
        elif m.group(3) is not None:
            alt, raw_src = m.group(2), m.group(3)
            local_src = assets.resolve_image(raw_src, doc_path)
            if local_src:
                parts.append(
                    f'<figure><img src="{_esc(local_src)}" alt="{_esc(alt)}" loading="lazy">'
                    + (f"<figcaption>{_esc(alt)}</figcaption>" if alt else "")
                    + "</figure>"
                )
            elif raw_src.startswith(("http://", "https://")):
                label = alt or raw_src
                parts.append(f'<a href="{_esc(raw_src)}" target="_blank" rel="noopener">[外链图片] {_esc(label)}</a>')
            else:
                parts.append(f'<span class="missing-img">[图片未加载: {_esc(alt or raw_src)}]</span>')
        elif m.group(5) is not None:
            label, href = m.group(4), m.group(5).strip()
            if href.startswith(("http://", "https://")):
                parts.append(f'<a href="{_esc(href)}" target="_blank" rel="noopener">{_esc(label)}</a>')
            elif href.startswith("#"):
                parts.append(f'<a href="{_esc(href)}">{_esc(label)}</a>')
            else:
                target_part = unquote(href.split("#", 1)[0])
                target = (doc_path.parent / target_part).resolve()
                target_id = doc_id_by_path.get(target)
                if target_id:
                    parts.append(f'<a href="#" data-doc-jump="{_esc(target_id)}">{_esc(label)}</a>')
                else:
                    parts.append(_esc(label))
        elif m.group(6) is not None:
            parts.append("<strong>" + render_inline(m.group(6), doc_path, assets, doc_id_by_path, stats) + "</strong>")
        elif m.group(7) is not None:
            parts.append("<del>" + render_inline(m.group(7), doc_path, assets, doc_id_by_path, stats) + "</del>")
        elif m.group(8) is not None:
            parts.append("<em>" + _esc(m.group(8)) + "</em>")
        else:
            stats["math"] += 1
            parts.append(f'<code class="math-inline">{_esc(m.group(9))}</code>')
        pos = m.end()
    parts.append(_esc(text[pos:]))
    return "".join(parts)


def render_document(
    doc_id: str,
    doc_path: Path,
    assets: AssetCollector,
    doc_id_by_path: dict[Path, str],
) -> dict:
    raw = doc_path.read_text(encoding="utf-8")
    # Strip optional YAML frontmatter from reading view while keeping source intact.
    raw = re.sub(r"^---\n.*?\n---\n", "", raw, count=1, flags=re.S)
    lines = raw.splitlines()

    toc: list[dict] = []
    out: list[str] = []
    stats = {"math": 0}
    doc_title = doc_path.stem
    heading_seq = 0
    i = 0

    def inl(s: str) -> str:
        return render_inline(s, doc_path, assets, doc_id_by_path, stats)

    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            raw_lang = stripped[3:].strip().split()[0] if stripped[3:].strip() else ""
            lang = re.sub(r"[^a-zA-Z0-9_-]", "", raw_lang)
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            else:
                assets.warnings.append(f"{doc_path.name}: unclosed code fence")
            cls = f' class="lang-{_esc(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{_esc(chr(10).join(code_lines))}</code></pre>")
            continue

        # Display math block $$...$$
        if stripped.startswith("$$"):
            math_lines: list[str] = []
            if stripped.endswith("$$") and len(stripped) >= 4:
                inner = stripped[2:-2].strip()
                if inner:
                    math_lines.append(inner)
                i += 1
            else:
                if len(stripped) > 2:
                    math_lines.append(stripped[2:])
                i += 1
                while i < len(lines) and not lines[i].strip().endswith("$$"):
                    math_lines.append(lines[i])
                    i += 1
                if i < len(lines):
                    tail = lines[i].strip()[:-2]
                    if tail:
                        math_lines.append(tail)
                    i += 1
                else:
                    assets.warnings.append(f"{doc_path.name}: unclosed $$ math block")
            stats["math"] += 1
            out.append(f'<div class="math-block"><code>{_esc(chr(10).join(math_lines))}</code></div>')
            continue

        # Horizontal rule
        if re.fullmatch(r"([-*_])\s*\1\s*\1[\s\1]*", stripped):
            out.append("<hr>")
            i += 1
            continue

        # Headings
        hm = re.match(r"^(#{1,6})\s+(.+?)\s*$", stripped)
        if hm:
            lvl = len(hm.group(1))
            text = hm.group(2)
            if lvl == 1 and doc_title == doc_path.stem:
                doc_title = text
            heading_seq += 1
            hid = f"{doc_id}-h{heading_seq}"
            if lvl <= 4:
                toc.append({"id": hid, "level": lvl, "text": text})
            out.append(f'<h{lvl} id="{hid}">{inl(text)}</h{lvl}>')
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            out.append("<blockquote>" + "<br>".join(inl(x) for x in q_lines) + "</blockquote>")
            continue

        # GFM Table
        if stripped.startswith("|") and i + 1 < len(lines) and lines[i + 1].strip().startswith("|"):
            rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                thead = "".join(f"<th>{inl(c)}</th>" for c in rows[0])
                tbody = "".join(
                    "<tr>" + "".join(f"<td>{inl(c)}</td>" for c in r) + "</tr>"
                    for r in rows[1:]
                )
                out.append(f'<div class="tw"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div>')
            continue

        # Unordered / Task list
        if re.match(r"^[-*+]\s+", stripped):
            items: list[str] = []
            while i < len(lines) and re.match(r"^\s*[-*+]\s+", lines[i]):
                item_text = re.sub(r"^\s*[-*+]\s+", "", lines[i]).strip()
                tm = re.match(r"^\[([ xX])\]\s+(.*)$", item_text)
                if tm:
                    checked = " checked" if tm.group(1).lower() == "x" else ""
                    items.append(
                        f'<li class="task"><input type="checkbox" disabled{checked}> {inl(tm.group(2))}</li>'
                    )
                else:
                    items.append(f"<li>{inl(item_text)}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < len(lines) and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_text = re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()
                items.append(f"<li>{inl(item_text)}</li>")
                i += 1
            out.append("<ol>" + "".join(items) + "</ol>")
            continue

        # Paragraph (always consume at least one line to prevent stalling on non-block syntax)
        para: list[str] = []
        while i < len(lines):
            cur = lines[i].strip()
            if not cur:
                break
            if para and (
                cur.startswith(("```", "$$", ">"))
                or bool(re.match(r"^#{1,6}\s+\S", cur))
                or bool(re.fullmatch(r"([-*_])\s*\1\s*\1[\s\1]*", cur))
                or (cur.startswith("|") and i + 1 < len(lines) and lines[i + 1].strip().startswith("|"))
                or bool(re.match(r"^[-*+]\s+", cur))
                or bool(re.match(r"^\d+\.\s+", cur))
            ):
                break
            para.append(cur)
            i += 1
        out.append("<p>" + " ".join(inl(p) for p in para) + "</p>")

    return {
        "id": doc_id,
        "title": doc_title,
        "source": str(doc_path),
        "toc": toc,
        "html": "\n".join(out),
        "math_count": stats["math"],
    }


def _build_html(title: str, docs: list[dict]) -> str:
    multi = len(docs) > 1
    doc_nav = ""
    if multi:
        doc_nav = (
            '<div class="sec-label">文章列表</div><div class="doc-list">'
            + "".join(
                f'<button class="doc-btn{" on" if idx == 0 else ""}" data-doc="{d["id"]}">{_esc(d["title"])}</button>'
                for idx, d in enumerate(docs)
            )
            + "</div>"
        )

    toc_blocks = "".join(
        f'<nav class="toc-block{" on" if idx == 0 else ""}" data-toc-for="{d["id"]}">'
        + "".join(
            f'<a class="lv{h["level"]}" href="#{h["id"]}">{_esc(h["text"])}</a>'
            for h in d["toc"]
        )
        + "</nav>"
        for idx, d in enumerate(docs)
    )

    articles = "".join(
        f'<article class="doc{" on" if idx == 0 else ""}" data-doc-body="{d["id"]}">'
        f'<div class="src-note">源文件：<code>{_esc(d["source"])}</code></div>'
        f'{d["html"]}</article>'
        for idx, d in enumerate(docs)
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title>
<style>
  :root{{--bg:#f8fafc;--card:#fff;--ink:#1e293b;--muted:#64748b;--line:#e2e8f0;--accent:#2563eb}}
  *{{box-sizing:border-box}}
  body{{margin:0;font:15px/1.7 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;color:var(--ink);background:var(--bg);display:flex;min-height:100vh}}
  aside{{width:270px;flex:0 0 270px;background:var(--card);border-right:1px solid var(--line);padding:18px 14px;position:sticky;top:0;height:100vh;overflow:auto}}
  .brand{{font-weight:700;font-size:16px;margin:0 0 14px;padding-bottom:10px;border-bottom:1px solid var(--line)}}
  .sec-label{{font-size:12px;color:var(--muted);margin:14px 0 6px;font-weight:600}}
  .doc-list{{display:flex;flex-direction:column;gap:4px}}
  .doc-btn{{text-align:left;border:1px solid transparent;background:transparent;padding:7px 10px;border-radius:6px;cursor:pointer;font:inherit;color:var(--ink)}}
  .doc-btn:hover{{background:#f1f5f9}}
  .doc-btn.on{{background:#eff6ff;color:var(--accent);border-color:#bfdbfe;font-weight:600}}
  .toc-block{{display:none;flex-direction:column;gap:2px}}
  .toc-block.on{{display:flex}}
  .toc-block a{{text-decoration:none;color:var(--muted);font-size:13px;padding:3px 6px;border-radius:4px}}
  .toc-block a:hover{{color:var(--accent);background:#f1f5f9}}
  .toc-block a.lv2{{padding-left:14px}}.toc-block a.lv3{{padding-left:24px}}.toc-block a.lv4{{padding-left:34px}}
  main{{flex:1;padding:28px 36px;max-width:940px;margin:0 auto}}
  article.doc{{display:none;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:30px 36px}}
  article.doc.on{{display:block}}
  .src-note{{font-size:12px;color:var(--muted);margin-bottom:16px;padding-bottom:10px;border-bottom:1px dashed var(--line)}}
  h1,h2,h3,h4{{line-height:1.35;margin-top:1.4em}}
  h1{{margin-top:0;font-size:24px}}h2{{font-size:19px;border-bottom:1px solid var(--line);padding-bottom:6px}}
  pre{{background:#0f172a;color:#e2e8f0;padding:14px 16px;border-radius:8px;overflow:auto;font-size:13px;line-height:1.5}}
  code{{background:#f1f5f9;padding:1px 5px;border-radius:4px;font-size:.9em}}
  pre code{{background:transparent;padding:0}}
  blockquote{{margin:14px 0;padding:8px 14px;border-left:3px solid var(--accent);background:#f8fafc;color:#334155}}
  .tw{{overflow-x:auto;margin:14px 0}}
  table{{border-collapse:collapse;width:100%;font-size:14px}}
  th,td{{border:1px solid var(--line);padding:8px 10px;text-align:left;vertical-align:top}}
  th{{background:#f8fafc;font-weight:600}}
  figure{{margin:16px 0;text-align:center}}
  figure img{{max-width:100%;height:auto;border:1px solid var(--line);border-radius:6px}}
  figcaption{{font-size:12px;color:var(--muted);margin-top:6px}}
  li.task{{list-style:none;margin-left:-18px}}
  .math-block{{background:#f8fafc;border:1px solid var(--line);border-radius:6px;padding:10px 14px;margin:12px 0;overflow:auto;text-align:center}}
  .math-inline{{background:#eef2ff;color:#3730a3}}
  .missing-img{{color:#b91c1c;font-size:13px}}
  @media (max-width:860px){{body{{flex-direction:column}}aside{{width:100%;height:auto;position:static}}main{{padding:16px}}article.doc{{padding:18px}}}}
</style>
</head>
<body>
<aside>
  <div class="brand">{_esc(title)}</div>
  {doc_nav}
  <div class="sec-label">目录</div>
  {toc_blocks}
</aside>
<main>{articles}</main>
<script>
(function () {{
  function showDoc(id) {{
    document.querySelectorAll('[data-doc]').forEach(function (b) {{ b.classList.toggle('on', b.getAttribute('data-doc') === id); }});
    document.querySelectorAll('[data-toc-for]').forEach(function (n) {{ n.classList.toggle('on', n.getAttribute('data-toc-for') === id); }});
    document.querySelectorAll('[data-doc-body]').forEach(function (a) {{ a.classList.toggle('on', a.getAttribute('data-doc-body') === id); }});
    window.scrollTo(0, 0);
  }}
  document.querySelectorAll('[data-doc]').forEach(function (b) {{
    b.addEventListener('click', function () {{ showDoc(b.getAttribute('data-doc')); }});
  }});
  document.addEventListener('click', function (e) {{
    var a = e.target && e.target.closest ? e.target.closest('[data-doc-jump]') : null;
    if (!a) return;
    e.preventDefault();
    showDoc(a.getAttribute('data-doc-jump'));
  }});
}})();
</script>
</body>
</html>
"""


def build_reading_view(
    files: list[Path],
    *,
    title: str | None = None,
    collection: str | None = None,
    out_root: Path = DEFAULT_OUT_ROOT,
) -> dict:
    if not files:
        raise ReaderError("at least one Markdown file is required")
    resolved_files: list[Path] = []
    seen_files: set[Path] = set()
    for f in files:
        p = f.expanduser().resolve()
        if not p.is_file():
            raise ReaderError(f"Markdown file not found: {f}")
        if p not in seen_files:
            seen_files.add(p)
            resolved_files.append(p)

    slug = _slugify(collection or resolved_files[0].stem)
    out_dir = (out_root.expanduser().resolve() / slug).resolve()
    if out_root.expanduser().resolve() not in out_dir.parents:
        raise ReaderError(f"invalid collection slug: {slug}")

    assets = AssetCollector(out_dir / "assets")
    doc_id_by_path = {p: f"doc-{idx}" for idx, p in enumerate(resolved_files, 1)}
    docs = [
        render_document(doc_id_by_path[p], p, assets, doc_id_by_path)
        for p in resolved_files
    ]
    page_title = title or (docs[0]["title"] if len(docs) == 1 else slug)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "index.html"
    out_file.write_text(_build_html(page_title, docs), encoding="utf-8")

    return {
        "ok": True,
        "title": page_title,
        "output": str(out_file),
        "url": out_file.as_uri(),
        "docs": [{"id": d["id"], "title": d["title"], "source": d["source"], "math_count": d["math_count"]} for d in docs],
        "math_count": sum(d["math_count"] for d in docs),
        "warnings": assets.warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a standalone HTML reading view from Markdown files.")
    ap.add_argument("files", nargs="+", help="Markdown file path(s)")
    ap.add_argument("--title", default=None, help="reading view title")
    ap.add_argument("--collection", default=None, help="stable output folder slug under --out")
    ap.add_argument("--out", default=str(DEFAULT_OUT_ROOT), help="output root directory (default: local/reader)")
    args = ap.parse_args(argv)
    try:
        result = build_reading_view(
            [Path(x) for x in args.files],
            title=args.title,
            collection=args.collection,
            out_root=Path(args.out),
        )
    except ReaderError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
