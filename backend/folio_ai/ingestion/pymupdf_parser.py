"""PyMuPDF parsing (PARSER=pymupdf): a much lighter alternative to Docling (docs/ai/architecture.md §19).

The parse is a list of items in reading order — headings, paragraphs, list items, captions, footnotes,
formulas and tables (with their cells), each with its page box — which `chunking.chunk_items` turns into
sections and passages with the same heading rules, token budget and citation blocks as the Docling path.
Two modes:

* **plain** (the default): PyMuPDF's own text blocks. Headings come from the PDF's outline and from font size
  and weight; tables from ruling lines; running heads and page numbers are dropped by position.
* **layout** (PYMUPDF_LAYOUT=true): PyMuPDF Layout, a small ONNX model (~50 MB on disk) that labels each
  region of a page and puts them in reading order, much like Docling's layout model. The backend needs
  ~380 MB more with it, for similar answers on the eval paper (docs/ai/architecture.md §19).

Unlike Docling it runs in the API process, with no PyTorch: a page takes well under a second. Pages are read
one at a time, which drives the progress bar and lets a cancel stop it.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from ..config import Settings
from .chunking import NUMBERED, TOP_LEVEL

ProgressFn = Callable[[int, int], None]
FORMAT = "folio-items"
FORMAT_VERSION = 1

# Ligatures and invisible characters that would otherwise split words for search and embedding.
_LIGATURES = str.maketrans({"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st", "­": "", "​": ""})
_SPACES = re.compile(r"\s+")
_GLYPH_BULLET = re.compile(r"^\s*[•◦▪‣∙·●○■□]\s*")
_LIST_START = re.compile(r"^\s*([•◦▪‣∙·●○■□–]|\(?[a-z0-9]{1,3}[.)])\s+")
_CAPTION = re.compile(r"^(fig(ure)?|table|algorithm|listing)\s*[0-9A-Z]+[.:]", re.I)
_PAGE_NUMBER = re.compile(r"^(page\s*)?[0-9ivxlc]{1,6}$", re.I)

# Layout classes that are page furniture or carry no text of their own.
_SKIP = {"page-header", "page-footer", "picture"}
_KINDS = {"title", "section-header", "text", "list-item", "caption", "footnote", "formula"}


def clean(text: str) -> str:
    return _SPACES.sub(" ", text.translate(_LIGATURES)).strip()


def join_lines(lines: list[str]) -> str:
    """Join a paragraph's lines. A hyphen at a line end before a lowercase letter is a broken word, unless the
    word was already hyphenated ("state-of-" + "the-art" is a compound); before a capital it stays, without
    a space ("Hewlett-" + "Packard")."""
    out = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if out.endswith("-") and line[:1].isalpha() and not out.endswith(" -"):
            last_word = out.rsplit(" ", 1)[-1]
            keep = line[:1].isupper() or "-" in last_word[:-1]
            out = (out if keep else out[:-1]) + line
        else:
            out = f"{out} {line}" if out else line
    return clean(out)


def _line_text(line: dict[str, Any]) -> str:
    """A line's spans, joined. Spans often end at a gap without a space character ("1" | "Introduction"), so a
    visible gap becomes a space; spans that touch (a font change mid-word, a subscript) join tightly."""
    out = ""
    prev_right: float | None = None
    for s in line.get("spans", []):
        text = s.get("text", "")
        if not text:
            continue
        bbox = s.get("bbox") or (0, 0, 0, 0)
        left, right = float(bbox[0]), float(bbox[2])
        gap = 0.12 * max(1.0, float(s.get("size", 10)))
        if out and prev_right is not None and not out.endswith(" ") and not text.startswith(" ") and left - prev_right > gap:
            out += " "
        out += text
        prev_right = right
    return out


class _Items:
    """The parse: pages and items in reading order."""

    def __init__(self) -> None:
        self.pages: list[dict[str, Any]] = []
        self.items: list[dict[str, Any]] = []

    def page(self, page_no: int, width: float, height: float) -> None:
        self.pages.append({"page": page_no, "width": round(width, 2), "height": round(height, 2)})

    def text(self, kind: str, page_no: int, rect: Any, text: str) -> None:
        text = clean(text)
        if kind == "list-item":
            text = _GLYPH_BULLET.sub("", text)  # keep "1." and "(a)", drop bullet glyphs
        if text:
            self.items.append({"kind": kind, "page": page_no, "rect": [round(float(v), 2) for v in rect], "text": text})

    def table(self, page_no: int, rect: Any, rows: list[list[Any]] | None, fallback_text: str) -> None:
        cells = [[clean(str(c)) if c is not None else "" for c in row] for row in (rows or [])]
        cells = [r for r in cells if any(r)]
        if not cells:
            self.text("text", page_no, rect, fallback_text)
            return
        flat = " ".join(c for r in cells for c in r if c)
        self.items.append({"kind": "table", "page": page_no, "rect": [round(float(v), 2) for v in rect], "text": flat, "rows": cells})


# ---------------------------------------------------------------------------------- layout mode
def _layout_page(out: _Items, page: Any, page_no: int, tables: bool) -> None:
    from pymupdf4llm.helpers.document_layout import parse_document

    parsed = parse_document(page.parent, pages=[page.number], use_ocr=False, show_progress=False)
    for box in parsed.pages[0].boxes:
        kind = box.boxclass
        rect = (box.x0, box.y0, box.x1, box.y1)
        if kind in _SKIP:
            continue
        if kind == "table":
            t = box.table or {}
            text = page.get_text("text", clip=rect)
            if tables:
                out.table(page_no, t.get("bbox") or rect, t.get("extract"), text)
            else:
                out.text("text", page_no, rect, text)
            continue
        if kind == "formula" or not box.textlines:
            text = page.get_text("text", clip=rect)
        else:
            text = join_lines([_line_text(line) for line in box.textlines])
        out.text(kind if kind in _KINDS else "text", page_no, rect, text)


# ---------------------------------------------------------------------------------- plain mode
def _dominant(spans: list[dict[str, Any]]) -> tuple[float, bool]:
    """(font size, bold) carrying most of the characters."""
    sizes: Counter[float] = Counter()
    bold = 0
    total = 0
    for s in spans:
        n = len(s.get("text", "").strip())
        sizes[round(float(s.get("size", 0)), 1)] += n
        total += n
        if s.get("flags", 0) & 16 or "bold" in s.get("font", "").lower():
            bold += n
    return (sizes.most_common(1)[0][0] if sizes else 0.0), total > 0 and bold * 2 > total


def _plain_page(out: _Items, page: Any, page_no: int, tables: bool, body_size: float, toc_titles: set[str]) -> None:
    import pymupdf

    flags = pymupdf.TEXT_PRESERVE_WHITESPACE | pymupdf.TEXT_MEDIABOX_CLIP | pymupdf.TEXT_DEHYPHENATE
    blocks = [blk for blk in page.get_text("dict", flags=flags)["blocks"] if blk.get("type") == 0]
    found = page.find_tables(use_layout=False).tables if tables else []
    table_rects = [pymupdf.Rect(t.bbox) for t in found]
    placed: set[int] = set()
    height = page.rect.height
    margin = 0.06 * height

    def in_table(rect: Any) -> int | None:
        c = pymupdf.Rect(rect)
        mid = pymupdf.Point((c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2)
        return next((i for i, r in enumerate(table_rects) if mid in r), None)

    def place_table(i: int) -> None:
        if i in placed:
            return
        placed.add(i)
        t = found[i]
        try:
            rows = t.extract()
        except Exception:  # noqa: BLE001 — a table PyMuPDF can't split into cells becomes plain text
            rows = None
        out.table(page_no, t.bbox, rows, page.get_text("text", clip=t.bbox))

    for blk in blocks:
        rect = blk["bbox"]
        # Rotated text is margin furniture (arXiv stamps, sideways running heads), not body text.
        if all(abs(line.get("dir", (1, 0))[1]) > 0.5 for line in blk.get("lines", [])):
            continue
        lines = [_line_text(line) for line in blk.get("lines", [])]
        text = join_lines(lines)
        if not text:
            continue
        ti = in_table(rect)
        if ti is not None:
            place_table(ti)  # where the table's first text block was
            continue
        # Running heads sit in the top and bottom margins; page numbers can sit a little further in.
        if (rect[3] <= margin or rect[1] >= height - margin) and len(text) < 100:
            continue
        if _PAGE_NUMBER.match(text) and (rect[3] <= 2 * margin or rect[1] >= height - 2 * margin):
            continue
        spans = [s for line in blk.get("lines", []) for s in line.get("spans", [])]
        size, bold = _dominant(spans)
        kind = "text"
        short = len(text) <= 150 and len(lines) <= 3 and not text.endswith((".", ",", ";", ":"))
        # A heading is in the outline, or set larger than the body, or bold and numbered or a standard name
        # ("Abstract", "References"). Bold alone isn't enough: author names and table labels are bold too.
        if short and (
            clean(text).casefold() in toc_titles
            or (body_size and size >= body_size * 1.15)
            or (bold and (NUMBERED.match(text) or TOP_LEVEL.match(text)) and size >= body_size * 0.95)
        ):
            kind = "section-header"
        elif _CAPTION.match(text):
            kind = "caption"
        elif _LIST_START.match(text) and len(lines) <= 6:
            kind = "list-item"
        out.text(kind, page_no, rect, text)
    for i in range(len(found)):  # tables without any text block of their own
        place_table(i)


def _body_size(doc: Any) -> float:
    """The font size carrying most of the document's characters."""
    sizes: Counter[float] = Counter()
    for page in doc:
        for blk in page.get_text("dict")["blocks"]:
            for line in blk.get("lines", []):
                for s in line.get("spans", []):
                    sizes[round(float(s.get("size", 0)), 1)] += len(s.get("text", "").strip())
    return sizes.most_common(1)[0][0] if sizes else 0.0


# ---------------------------------------------------------------------------------- parser
def _out_of_memory(e: BaseException) -> bool:
    """A failed allocation, as Python, onnxruntime ("bad allocation") or Windows (error 1455) reports it."""
    low = str(e).lower()
    return isinstance(e, MemoryError) or "bad alloc" in low or "1455" in low or "paging file" in low or "not enough memory" in low


def read_pdf(
    pdf_path: str,
    *,
    layout: bool,
    tables: bool = True,
    on_progress: ProgressFn | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Read a PDF into items. Raises IngestionError for unreadable, locked, cancelled or timed-out reads."""
    import pymupdf

    from .pipeline import IngestionError

    if layout:
        import pymupdf4llm  # noqa: F401 — registers PyMuPDF Layout with PyMuPDF
    # Without the layout model, PyMuPDF's text and table finders must not consult it either.
    pymupdf._layout_enabled = layout  # type: ignore[attr-defined]
    try:
        doc = pymupdf.open(pdf_path)
    except Exception as e:  # noqa: BLE001
        raise IngestionError("This file isn't a readable PDF (it may be damaged).") from e
    try:
        if doc.needs_pass:
            raise IngestionError("This PDF is password-protected, so it can't be read.")
        out = _Items()
        total = len(doc)
        body = 0.0 if layout else _body_size(doc)
        toc = set() if layout else {clean(t).casefold() for _, t, _ in doc.get_toc(simple=True)}
        for page in doc:
            if should_stop():
                raise IngestionError("Preparation was cancelled.")
            if deadline is not None and time.monotonic() > deadline:
                raise IngestionError("Reading the document took too long and was stopped.")
            page_no = page.number + 1
            out.page(page_no, page.rect.width, page.rect.height)
            try:
                if layout:
                    _layout_page(out, page, page_no, tables)
                else:
                    _plain_page(out, page, page_no, tables, body, toc)
            except Exception as e:  # noqa: BLE001
                if _out_of_memory(e):
                    raise IngestionError(
                        "The server ran out of memory while reading the document. Try again when it's less busy"
                        + (", or turn off PYMUPDF_LAYOUT, which needs a few hundred MB more." if layout else ".")
                    ) from e
                raise
            if on_progress:
                on_progress(page_no, total)
        title = clean((doc.metadata or {}).get("title") or "") or None
        return {
            "format": FORMAT,
            "version": FORMAT_VERSION,
            "parser": "pymupdf-layout" if layout else "pymupdf-plain",
            "title": title,
            "page_count": total,
            "pages": out.pages,
            "items": out.items,
        }
    finally:
        doc.close()


class PyMuPDFParser:
    """The Parser the pipeline uses with PARSER=pymupdf. One document at a time; cancel() stops between pages."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._cancel = threading.Event()
        self._lock = threading.Lock()

    def cancel(self) -> None:
        self._cancel.set()

    def close(self) -> None:
        pass

    def parse(self, pdf_path: str, out_json: str, on_progress: ProgressFn | None = None) -> None:
        st = self.settings
        with self._lock:
            self._cancel.clear()
            parsed = read_pdf(
                pdf_path,
                layout=st.pymupdf_layout,
                tables=st.parse_tables,
                on_progress=on_progress,
                should_stop=self._cancel.is_set,
                deadline=time.monotonic() + st.parse_timeout_s,
            )
            Path(out_json).write_text(json.dumps(parsed, ensure_ascii=False), encoding="utf-8")
