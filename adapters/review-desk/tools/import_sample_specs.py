#!/usr/bin/env python3
"""Import window.PRD_DATA from a local review-console HTML into git-ignored local/specs.json.

Keeps confidential PRD text and screenshots strictly inside git-ignored local/.
Standard library only.
"""
from __future__ import annotations

import argparse
from html import escape as html_escape, unescape as html_unescape
from html.parser import HTMLParser
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Active / dangerous elements dropped together with their inner content.
DROP_WITH_BODY_TAGS = frozenset({"script", "iframe", "object", "applet", "noscript"})
# Standalone dangerous elements dropped without skipping subsequent siblings.
DROP_SELF_TAGS = frozenset({"embed", "base", "meta", "link"})
VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
URI_ATTRS = frozenset({"href", "src", "action", "formaction", "xlink:href", "poster", "background"})
DANGEROUS_SCHEME_RE = re.compile(r"^(?:javascript|vbscript):|^data:text/html\b", re.I)
STRIP_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")


def _is_dangerous_uri(value: str) -> bool:
    normalized = STRIP_CTRL_WS_RE.sub("", value)
    return bool(DANGEROUS_SCHEME_RE.match(normalized))


class _SafeHTMLSanitizer(HTMLParser):
    """HTMLParser-based sanitizer stripping scripts, active embeds, on* handlers, and dangerous URIs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: list[str] = []
        self._skip_stack: list[str] = []

    def _clean_attrs(self, attrs: list[tuple[str, str | None]]) -> str:
        parts: list[str] = []
        for raw_name, raw_val in attrs:
            name = (raw_name or "").strip().lower()
            if not name or name.startswith("on") or name == "srcdoc":
                continue
            if raw_val is None:
                parts.append(f" {name}")
                continue
            decoded = html_unescape(raw_val)
            if name in URI_ATTRS and _is_dangerous_uri(decoded):
                continue
            parts.append(f' {name}="{html_escape(decoded, quote=True)}"')
        return "".join(parts)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if self._skip_stack:
            if low in DROP_WITH_BODY_TAGS:
                self._skip_stack.append(low)
            return
        if low in DROP_WITH_BODY_TAGS:
            self._skip_stack.append(low)
            return
        if low in DROP_SELF_TAGS:
            return
        self._out.append(f"<{low}{self._clean_attrs(attrs)}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if self._skip_stack or low in DROP_WITH_BODY_TAGS or low in DROP_SELF_TAGS:
            return
        self._out.append(f"<{low}{self._clean_attrs(attrs)}>")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if self._skip_stack:
            if low in self._skip_stack:
                while self._skip_stack and self._skip_stack.pop() != low:
                    pass
            return
        if low in DROP_SELF_TAGS or low in VOID_TAGS:
            return
        self._out.append(f"</{low}>")

    def handle_data(self, data: str) -> None:
        if not self._skip_stack:
            self._out.append(html_escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        if not self._skip_stack:
            self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if not self._skip_stack:
            self._out.append(f"&#{name};")

    def result(self) -> str:
        return "".join(self._out)


def sanitize_html(html: str) -> str:
    """Strip inline scripts, active tags, on* handlers, and dangerous URIs from imported HTML."""
    parser = _SafeHTMLSanitizer()
    parser.feed(html)
    parser.close()
    return parser.result()


def extract_prd_data(html_path: Path) -> dict:
    text = html_path.read_text(encoding="utf-8")
    marker = "window.PRD_DATA = "
    idx = text.find(marker)
    if idx < 0:
        raise ValueError(f"window.PRD_DATA not found in {html_path}")
    decoder = json.JSONDecoder()
    data, _ = decoder.raw_decode(text, idx + len(marker))
    if not isinstance(data, dict) or "books" not in data or "specs" not in data:
        raise ValueError("PRD_DATA missing books or specs")

    for book in data.get("books", []):
        if isinstance(book.get("shared"), str):
            book["shared"] = sanitize_html(book["shared"])
        if isinstance(book.get("intro"), str):
            book["intro"] = sanitize_html(book["intro"])
        if isinstance(book.get("flow"), dict):
            book["flow"] = {k: sanitize_html(v) if isinstance(v, str) else v
                            for k, v in book["flow"].items()}

    for spec in data.get("specs", {}).values():
        for sec in spec.get("sections", []):
            if isinstance(sec.get("html"), str):
                sec["html"] = sanitize_html(sec["html"])
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Import PRD_DATA from a local review console HTML.")
    ap.add_argument("--html", required=True, help="path to local review-console.html")
    ap.add_argument("--out", default=str(ROOT / "local" / "specs.json"),
                    help="output JSON path (default: local/specs.json)")
    args = ap.parse_args(argv)

    src = Path(args.html).expanduser().resolve()
    if not src.is_file():
        print(f"import_sample_specs: file not found: {src}", file=sys.stderr)
        return 1
    out_path = Path(args.out).expanduser().resolve()
    data = extract_prd_data(src)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"import_sample_specs: {len(data['books'])} books, {len(data['specs'])} features -> {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
