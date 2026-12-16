"""The PyMuPDF parser (PARSER=pymupdf): items with page boxes, sections and passages, both modes, and the API."""

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from folio_ai.app import create_app
from folio_ai.config import Settings
from folio_ai.ingestion.chunking import chunk_items
from folio_ai.ingestion.pipeline import IngestionError
from folio_ai.ingestion.pymupdf_parser import PyMuPDFParser, join_lines, read_pdf
from folio_ai.services import Services
from tests.conftest import wait_for

DOC = "p" * 64
PARAGRAPH = (
    "We measured the brightness of paraffin lamps with a photometer at fixed distances from the lantern. "
    "Each reading was repeated three times, and the keepers noted the wick height before every reading."
)


def make_paper(path: Path) -> None:
    """A two-page 'paper': a large title, numbered bold headings, a paragraph with a broken word, a bulleted
    list, a ruled table with its caption, and page numbers in the footer."""
    import pymupdf

    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 90), "Lanterns and Light", fontsize=22, fontname="hebo")
    p1.insert_text((72, 150), "1 Introduction", fontsize=13, fontname="hebo")
    p1.insert_textbox(pymupdf.Rect(72, 160, 520, 230), "Lighthouse keepers trimmed the lantern wick every evening so the beam stayed bright and steady through the night.", fontsize=10)
    p1.insert_text((72, 260), "2 Method", fontsize=13, fontname="hebo")
    p1.insert_textbox(pymupdf.Rect(72, 270, 520, 340), PARAGRAPH, fontsize=10)
    p1.insert_text((72, 370), "• Keepers lit the lamps at dusk.", fontsize=10)
    p1.insert_text((72, 385), "• Inspectors visited every month.", fontsize=10)
    # A ruled 3x3 table.
    x, y, w, h = [72, 210, 350, 490], [420, 440, 460, 480], 0, 0
    for yy in y:
        p1.draw_line((x[0], yy), (x[-1], yy))
    for xx in x:
        p1.draw_line((xx, y[0]), (xx, y[-1]))
    rows = [["Lamp", "Brightness", "Wick"], ["Paraffin", "40 cd", "trimmed"], ["Whale oil", "25 cd", "untrimmed"]]
    for i, row in enumerate(rows):
        for j, cell in enumerate(row):
            p1.insert_text((x[j] + 4, y[i] + 14), cell, fontsize=10)
    p1.insert_text((72, 500), "Table 1: Brightness of the lamps we measured.", fontsize=9)
    p1.insert_text((290, 810), "1", fontsize=9)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 90), "2.1 Calibration", fontsize=12, fontname="hebo")
    p2.insert_textbox(pymupdf.Rect(72, 100, 520, 170), "The photometer was calibrated against a standard candle before each session.", fontsize=10)
    p2.insert_text((72, 200), "3 Results", fontsize=13, fontname="hebo")
    p2.insert_textbox(pymupdf.Rect(72, 210, 520, 280), "Paraffin lamps were forty percent brighter after the wick was trimmed.", fontsize=10)
    p2.insert_text((290, 810), "2", fontsize=9)
    doc.save(path)
    doc.close()


@pytest.fixture(scope="module")
def paper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("pdf") / "paper.pdf"
    make_paper(path)
    return path


def chunked(paper: Path, tmp_path: Path, *, layout: bool) -> Any:
    parsed = tmp_path / "parsed.json"
    parsed.write_text(json.dumps(read_pdf(str(paper), layout=layout)), encoding="utf-8")
    return chunk_items(DOC, parsed, "fake-embed-64", 512)


def test_join_lines_mends_broken_words() -> None:
    assert join_lines(["The light-", "house keeper", "trimmed the wick -", "always"]) == "The lighthouse keeper trimmed the wick - always"
    assert join_lines(["state-of-", "the-art"]) == "state-of-the-art"
    assert join_lines(["Hewlett-", "Packard printers"]) == "Hewlett-Packard printers"  # a hyphen before a capital stays


def test_plain_mode_finds_sections_table_and_drops_page_numbers(paper: Path, tmp_path: Path) -> None:
    d = chunked(paper, tmp_path, layout=False)
    assert d.title == "Lanterns and Light"
    assert d.page_count == 2
    titles = {s.title: s for s in d.sections}
    assert {"1 Introduction", "2 Method", "2.1 Calibration", "3 Results"} <= set(titles)
    assert titles["2.1 Calibration"].parent_id == titles["2 Method"].id
    assert (titles["2.1 Calibration"].page_start, titles["2.1 Calibration"].page_end) == (2, 2)

    text = "\n".join(c.text for c in d.chunks)
    assert "Paraffin | 40 cd | trimmed" in text  # the table, row by row
    assert "Table 1: Brightness" in text
    assert not any(line.strip() in ("1", "2") for c in d.chunks for line in c.text.splitlines())

    method = next(c for c in d.chunks if "photometer at fixed distances" in c.text)
    assert method.heading_path == ["Lanterns and Light", "2 Method"] or method.heading_path == ["2 Method"]
    assert "table" in next(c for c in d.chunks if "Whale oil" in c.text).kinds
    # Boxes are normalised to the page; the paragraph was set 270-340 pt down an 842 pt page.
    loc = next(b for b in method.blocks if "photometer at fixed distances" in b["text"])["locations"][0]
    assert loc["page"] == 1 and 0.3 < loc["rect"]["y"] < 0.36
    for c in d.chunks:
        assert c.id.startswith(f"{DOC}:c") and c.locations
        for loc in c.locations:
            r = loc["rect"]
            assert 0 <= r["x"] < 1 and 0 <= r["y"] < 1 and r["x"] + r["w"] <= 1 and r["y"] + r["h"] <= 1


def test_layout_mode_reads_the_same_paper(paper: Path, tmp_path: Path) -> None:
    d = chunked(paper, tmp_path, layout=True)
    titles = {s.title for s in d.sections}
    assert {"2 Method", "2.1 Calibration", "3 Results"} <= titles
    text = "\n".join(c.text for c in d.chunks)
    assert "photometer at fixed distances" in text and "standard candle" in text
    assert "Whale oil" in text
    assert all(c.locations for c in d.chunks)


def test_progress_cancel_and_locked_pdfs(paper: Path, tmp_path: Path) -> None:
    import pymupdf

    seen: list[tuple[int, int]] = []
    read_pdf(str(paper), layout=False, on_progress=lambda done, total: seen.append((done, total)))
    assert seen == [(1, 2), (2, 2)]

    with pytest.raises(IngestionError, match="cancelled"):
        read_pdf(str(paper), layout=False, should_stop=lambda: True)

    locked = tmp_path / "locked.pdf"
    doc = pymupdf.open(paper)
    doc.save(locked, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    doc.close()
    with pytest.raises(IngestionError, match="password"):
        read_pdf(str(locked), layout=False)

    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.7 this is not really a pdf")
    with pytest.raises(IngestionError, match="readable PDF"):
        read_pdf(str(broken), layout=False)


def test_running_out_of_memory_says_so(paper: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from folio_ai.ingestion import pymupdf_parser

    def fail(*_: Any) -> None:
        raise RuntimeError("[ONNXRuntimeError] : 6 : RUNTIME_EXCEPTION : Status Message: bad allocation")

    monkeypatch.setattr(pymupdf_parser, "_plain_page", fail)
    with pytest.raises(IngestionError, match="ran out of memory"):
        read_pdf(str(paper), layout=False)


def test_a_long_table_is_cut_between_rows_with_its_header(tmp_path: Path) -> None:
    parsed = tmp_path / "parsed.json"
    rows = [["Year", "Keeper", "Lamp"]] + [[str(1800 + i), f"Keeper number {i}", "paraffin lamp with a trimmed wick"] for i in range(60)]
    parsed.write_text(
        json.dumps({"page_count": 1, "pages": [{"page": 1, "width": 600, "height": 800}], "items": [{"kind": "table", "page": 1, "rect": [50, 50, 550, 750], "text": "", "rows": rows}]}),
        encoding="utf-8",
    )
    d = chunk_items(DOC, parsed, "fake-embed-64", 200)
    assert len(d.chunks) > 1
    for c in d.chunks:
        assert c.text.startswith("Year | Keeper | Lamp")
        assert c.token_count <= 200
    body = "\n".join(c.text for c in d.chunks)
    assert all(f"{1800 + i} | Keeper number {i} |" in body for i in range(60))


def test_the_backend_prepares_documents_with_pymupdf(settings: Settings, services: Services, paper: Path) -> None:
    settings.parser = "pymupdf"
    settings.pymupdf_layout = False
    settings.quick_index = True  # PyMuPDF documents skip the quick pass: the full pass is as quick
    data = paper.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    with TestClient(create_app(settings, services=services)) as c:
        c.app.state.rt.worker.poll_s = 0.05
        assert c.get("/api/ai/health").json()["parser"] == "pymupdf-plain"
        r = c.post("/api/ai/documents", files={"file": ("paper.pdf", data, "application/pdf")}, data={"sha256": digest})
        assert r.status_code == 202, r.text
        doc: dict[str, Any] = {}

        def ready() -> bool:
            doc.update(c.get(f"/api/ai/documents/{digest}").json())
            return doc["status"] in ("ready", "failed")

        wait_for(ready, timeout=60)
        assert doc["status"] == "ready", doc
        assert doc["index"] == "full" and not doc["refining"]
        assert doc["pageCount"] == 2
        chunks = c.get(f"/api/ai/documents/{digest}/chunks", params={"limit": 500}).json()["items"]
        assert all(ch["id"].startswith(f"{digest}:c") for ch in chunks)
        assert settings.parsed_path(digest).name == f"{digest}.pymupdf-plain.v{settings.parse_version}.json"
        assert settings.parsed_path(digest).exists()
        hits = c.post(f"/api/ai/documents/{digest}/search", json={"query": "standard candle calibration", "limit": 3}).json()["hits"]
        assert "standard candle" in hits[0]["text"]
        sections = c.get(f"/api/ai/documents/{digest}/sections").json()
        assert "2.1 Calibration" in json.dumps(sections)


def test_pymupdf_backend_never_imports_torch_or_docling() -> None:
    """The point of the PyMuPDF parser: the API process stays free of PyTorch and Docling."""
    import subprocess

    code = (
        "import sys, json\n"
        "from folio_ai.ingestion.pymupdf_parser import read_pdf\n"
        "from folio_ai.ingestion.chunking import chunk_items\n"
        "import folio_ai.app, folio_ai.ingestion.pipeline, folio_ai.ingestion.quick\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[0] in ('torch', 'transformers', 'docling', 'docling_core'))))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(__file__).resolve().parents[1])
    assert out.returncode == 0, out.stderr[-2000:]
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []
