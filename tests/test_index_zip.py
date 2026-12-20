"""Tests for automatic circular PDF ZIP extraction and discovery in core/index.py."""

from __future__ import annotations

import shutil
import stat
import zipfile
from pathlib import Path

import pytest

import core.index as index
import core.pipeline as pipeline
import core.retriever as retriever


def _make_pdf_bytes(text: str = "VTU Official Circular") -> bytes:
    return f"%PDF-1.4\n% {text}\n".encode("utf-8")


def test_extracts_nested_pdfs_and_prevents_repeat_extraction(tmp_path, monkeypatch):
    """Nested folders inside ZIP are flattened into pdf_dir and not re-extracted on repeat calls."""
    pdf_dir = tmp_path / "data" / "circulars"
    pdf_dir.mkdir(parents=True)
    zip_path = pdf_dir / index.CIRCULARS_ZIP_NAME

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("circulars/", b"")
        zf.writestr("circulars/nested/one.pdf", _make_pdf_bytes("one"))
        zf.writestr("deep/folder/two.pdf", _make_pdf_bytes("two"))
        zf.writestr("circulars/ignore_me.txt", b"not a pdf")

    monkeypatch.setattr(index, "PDF_DIR", pdf_dir)
    monkeypatch.setattr(index, "CIRCULARS_ZIP_PATH", zip_path)

    extracted = index.ensure_circulars_extracted()
    assert [p.name for p in extracted] == ["one.pdf", "two.pdf"]
    assert (pdf_dir / "one.pdf").is_file()
    assert (pdf_dir / "two.pdf").is_file()
    assert not (pdf_dir / "ignore_me.txt").exists()
    assert not (pdf_dir / "circulars").exists()

    # Second call must skip ZIP extraction when PDFs already exist
    def fail_zipfile(*args, **kwargs):
        raise AssertionError("ZipFile should not be opened when PDFs already exist")

    monkeypatch.setattr(index.zipfile, "ZipFile", fail_zipfile)
    again = index.ensure_circulars_extracted()
    assert [p.name for p in again] == ["one.pdf", "two.pdf"]


def test_missing_zip_raises_clear_file_not_found(tmp_path, monkeypatch):
    """Missing both PDFs and ZIP raises FileNotFoundError and pipeline surfaces it as Unverified."""
    pdf_dir = tmp_path / "data" / "circulars"
    pdf_dir.mkdir(parents=True)
    missing_zip = pdf_dir / index.CIRCULARS_ZIP_NAME

    monkeypatch.setattr(index, "PDF_DIR", pdf_dir)
    monkeypatch.setattr(index, "CIRCULARS_ZIP_PATH", missing_zip)
    monkeypatch.setattr(index, "_cache", {})

    with pytest.raises(FileNotFoundError, match="ZIP archive not found"):
        index.load_clauses()

    monkeypatch.setattr(
        pipeline,
        "extract_claim",
        lambda msg: {"circular_no": "VTU/Exam/2026-2027/1", "new_date": "2026-12-15"},
    )
    res = pipeline.verify_notice("VTU notice circular")
    assert res["verdict"] == "Unverified"
    assert "error" in res
    assert "Stage 'search' failed" in res["error"]


def test_corrupted_zip_raises_runtime_error_with_no_partial_files(tmp_path):
    """Corrupted or empty ZIP fails cleanly without leaving partial PDFs behind."""
    pdf_dir = tmp_path / "circulars"
    pdf_dir.mkdir(parents=True)
    corrupt_zip = pdf_dir / index.CIRCULARS_ZIP_NAME
    corrupt_zip.write_bytes(b"not a valid zip archive")

    with pytest.raises(RuntimeError, match="Failed to extract circular PDFs"):
        index.ensure_circulars_extracted(pdf_dir=pdf_dir, zip_path=corrupt_zip)
    assert list(pdf_dir.glob("*.pdf")) == []

    empty_zip = pdf_dir / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("circulars/readme.txt", b"no pdfs here")

    with pytest.raises(RuntimeError, match="contains no PDF files"):
        index.ensure_circulars_extracted(pdf_dir=pdf_dir, zip_path=empty_zip)
    assert list(pdf_dir.glob("*.pdf")) == []


@pytest.mark.parametrize(
    "unsafe_member",
    [
        "../outside.pdf",
        "circulars/../../outside.pdf",
        "/abs/path/evil.pdf",
        "C:\\Windows\\evil.pdf",
    ],
)
def test_unsafe_zip_paths_are_rejected(tmp_path, unsafe_member):
    """Zip-slip traversal and absolute paths are rejected without writing outside pdf_dir."""
    pdf_dir = tmp_path / "data" / "circulars"
    pdf_dir.mkdir(parents=True)
    zip_path = pdf_dir / index.CIRCULARS_ZIP_NAME

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(unsafe_member, _make_pdf_bytes("evil"))

    with pytest.raises(ValueError, match="Unsafe"):
        index.ensure_circulars_extracted(pdf_dir=pdf_dir, zip_path=zip_path)

    assert not (tmp_path / "outside.pdf").exists()
    assert not (tmp_path / "data" / "outside.pdf").exists()
    assert list(pdf_dir.glob("*.pdf")) == []


def test_unsafe_symlink_entry_in_zip_is_rejected(tmp_path):
    """ZIP entries marked as Unix symlinks are rejected."""
    pdf_dir = tmp_path / "circulars"
    pdf_dir.mkdir(parents=True)
    zip_path = pdf_dir / index.CIRCULARS_ZIP_NAME

    info = zipfile.ZipInfo("circulars/link.pdf")
    info.create_system = 3  # Unix
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(info, b"/etc/passwd")

    with pytest.raises(ValueError, match="symlink"):
        index.ensure_circulars_extracted(pdf_dir=pdf_dir, zip_path=zip_path)
    assert list(pdf_dir.glob("*.pdf")) == []


def test_render_like_zip_only_corpus_extracts_all_113_and_verifies(tmp_path, monkeypatch):
    """Simulate Render: only circulars_zip-min.zip exists initially; verify 113 PDFs + search + pipeline."""
    repo_zip = Path(__file__).resolve().parent.parent / "data" / "circulars" / "circulars_zip-min.zip"
    if not repo_zip.is_file():
        pytest.skip("Repository circulars_zip-min.zip not present")

    sim_pdf_dir = tmp_path / "data" / "circulars"
    sim_pdf_dir.mkdir(parents=True)
    sim_zip = sim_pdf_dir / "circulars_zip-min.zip"
    shutil.copy2(repo_zip, sim_zip)

    sim_parsed_dir = tmp_path / "store" / "parsed"
    shutil.copytree(index.PARSED_DIR, sim_parsed_dir)

    monkeypatch.setattr(index, "PDF_DIR", sim_pdf_dir)
    monkeypatch.setattr(index, "CIRCULARS_ZIP_PATH", sim_zip)
    monkeypatch.setattr(index, "PARSED_DIR", sim_parsed_dir)
    monkeypatch.setattr(index, "_cache", {})

    # 1. Before extraction, directory has 0 PDFs
    assert list(sim_pdf_dir.glob("*.pdf")) == []

    # 2. Run load_clauses() (PDF discovery entry point used by get_index / search)
    clauses = index.load_clauses()
    extracted_pdfs = sorted(sim_pdf_dir.glob("*.pdf"))
    assert len(extracted_pdfs) == 113
    assert len(clauses) == 608

    # 3. Run retrieval search + verify_notice with stubbed embedding encoder and LLM stages
    class _FakeModel:
        def encode(self, texts, normalize_embeddings=True, show_progress_bar=False):
            import numpy as np

            if isinstance(texts, str):
                return np.ones(384, dtype=np.float32) / np.sqrt(384.0)
            return np.ones((len(texts), 384), dtype=np.float32) / np.sqrt(384.0)

    monkeypatch.setattr(index, "_get_model", lambda: _FakeModel())
    bm25, built_clauses = index.get_index()
    assert len(built_clauses) == 608
    emb, _ = index.get_embeddings()
    assert emb.shape == (608, 384)

    hits = retriever.search("VTU/Exam/QPDS/CW(1)/2026-2027/870", k=5)
    assert len(hits) > 0

    monkeypatch.setattr(
        pipeline,
        "extract_claim",
        lambda msg: {
            "event": "timetable",
            "exam": "B.E./B.Tech.",
            "new_date": None,
            "notice_date": "2026-08-22",
            "circular_no": "VTU/Exam/QPDS/CW(1)/2026-2027/870",
            "issuer": "VTU",
        },
    )
    monkeypatch.setattr(
        pipeline,
        "verify",
        lambda claim, h: {
            "result": "supports",
            "circular_no": "VTU/Exam/QPDS/CW(1)/2026-2027/870",
            "file": h[0]["file"] if h else None,
            "page": h[0]["page"] if h else None,
            "clause": h[0]["text"][:120] if h else None,
        },
    )

    res = pipeline.verify_notice(
        "VTU circular VTU/Exam/QPDS/CW(1)/2026-2027/870 dated 22-08-2026 regarding Draft Time Table."
    )
    assert res["verdict"] == "Verified"
    assert "error" not in res
    assert len(res["hits"]) > 0
