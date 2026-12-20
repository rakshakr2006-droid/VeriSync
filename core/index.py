"""
Module: core/index.py
Owner: P2 (index/search/evaluation)

Purpose:
Build the search index from the real VTU circulars in data/circulars:
parse_pdf -> extract_metadata -> chunk_document, with parsed pages cached
in store/parsed so each PDF is processed only once. Also builds dense
(embedding) vectors for the clauses, cached in store/embeddings.npy.
"""
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import zipfile
import zlib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import List, Optional

import numpy as np
from rank_bm25 import BM25Okapi

from core.parser import parse_pdf
from core.metadata import extract_metadata
from core.chunker import chunk_document

ROOT = Path(__file__).resolve().parent.parent
PDF_DIR = ROOT / "data" / "circulars"
CIRCULARS_ZIP_NAME = "circulars_zip-min.zip"
CIRCULARS_ZIP_PATH = PDF_DIR / CIRCULARS_ZIP_NAME
PARSED_DIR = ROOT / "store" / "parsed"
EMB_PATH = ROOT / "store" / "embeddings.npy"
MODEL_NAME = "all-MiniLM-L6-v2"

STOP_WORDS = {"a", "an", "the", "to", "of", "on", "in", "is", "are", "at",
              "for", "and", "or", "be", "will", "by", "from", "with", "all"}

_cache = {}
_extract_lock = threading.Lock()


def tokenize(text):
    """Lowercase, keep letters and digits, drop stop words."""
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [w for w in words if w not in STOP_WORDS]


def _cache_path(pdf):
    return PARSED_DIR / (pdf.stem + ".json")


def _validate_zip_member_path(raw_name: str, external_attr: int) -> PurePosixPath:
    """Validate a ZIP entry path and reject absolute paths, traversals, or symlinks."""
    if not raw_name or "\x00" in raw_name:
        raise ValueError(f"Unsafe ZIP entry path: {raw_name!r}")
    if raw_name.startswith(("/", "\\")) or PureWindowsPath(raw_name).drive:
        raise ValueError(f"Unsafe absolute ZIP entry path: {raw_name!r}")

    normalized = raw_name.replace("\\", "/")
    posix_path = PurePosixPath(normalized)
    if posix_path.is_absolute() or ".." in posix_path.parts:
        raise ValueError(f"Unsafe ZIP entry path traversal: {raw_name!r}")
    if posix_path.parts and ":" in posix_path.parts[0]:
        raise ValueError(f"Unsafe ZIP drive path: {raw_name!r}")

    mode = (external_attr >> 16) & 0o170000
    if stat.S_ISLNK(mode):
        raise ValueError(f"Unsafe symlink entry in ZIP: {raw_name!r}")

    return posix_path


def ensure_circulars_extracted(
    pdf_dir: Optional[Path] = None,
    zip_path: Optional[Path] = None,
) -> List[Path]:
    """Ensure circular PDFs exist in pdf_dir, extracting circulars_zip-min.zip once if needed."""
    target_dir = Path(pdf_dir) if pdf_dir is not None else PDF_DIR
    candidate_in_dir = target_dir / CIRCULARS_ZIP_NAME
    if zip_path is not None:
        archive_path = Path(zip_path)
    elif pdf_dir is not None or candidate_in_dir.is_file():
        archive_path = candidate_in_dir
    else:
        archive_path = CIRCULARS_ZIP_PATH

    with _extract_lock:
        target_dir.mkdir(parents=True, exist_ok=True)
        existing_pdfs = sorted(target_dir.glob("*.pdf"))
        if existing_pdfs:
            return existing_pdfs

        if not archive_path.is_file():
            raise FileNotFoundError(
                f"No PDFs found in {target_dir} and ZIP archive not found at {archive_path}"
            )

        resolved_target = target_dir.resolve()
        resolved_archive = archive_path.resolve()
        staged_names: set[str] = set()

        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                with tempfile.TemporaryDirectory(dir=resolved_target, prefix=".tmp_extract_") as tmp_dir:
                    tmp_path = Path(tmp_dir)
                    extracted_files: List[Path] = []

                    for info in zf.infolist():
                        posix_path = _validate_zip_member_path(info.filename, info.external_attr)
                        if info.is_dir():
                            continue
                        if "__MACOSX" in posix_path.parts or posix_path.name.startswith("._"):
                            continue
                        if posix_path.suffix.lower() != ".pdf":
                            continue

                        dest_name = posix_path.name
                        if not dest_name or dest_name in {".", ".."} or "/" in dest_name or "\\" in dest_name:
                            raise ValueError(f"Unsafe PDF filename in ZIP: {info.filename!r}")

                        final_dest = (resolved_target / dest_name).resolve()
                        if final_dest.parent != resolved_target or final_dest == resolved_archive:
                            raise ValueError(f"Unsafe extraction target for ZIP entry: {info.filename!r}")

                        if dest_name in staged_names:
                            continue
                        staged_names.add(dest_name)

                        staged_file = tmp_path / dest_name
                        with zf.open(info, "r") as src, open(staged_file, "wb") as dst:
                            shutil.copyfileobj(src, dst, length=64 * 1024)
                        extracted_files.append(staged_file)

                    if not extracted_files:
                        raise RuntimeError(f"ZIP archive {archive_path} contains no PDF files.")

                    for staged_file in extracted_files:
                        os.replace(staged_file, resolved_target / staged_file.name)
        except (ValueError, FileNotFoundError, RuntimeError):
            raise
        except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, zlib.error, NotImplementedError, OSError) as exc:
            raise RuntimeError(f"Failed to extract circular PDFs from {archive_path}: {exc}") from exc

        return sorted(target_dir.glob("*.pdf"))


def get_pages(pdf):
    """Return parsed pages for one PDF, using the cache in store/parsed."""
    cache_file = _cache_path(pdf)
    stat = pdf.stat()
    stamp = {"size": stat.st_size, "mtime": int(stat.st_mtime)}

    if cache_file.exists():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            if saved.get("stamp") == stamp:
                return saved["pages"]
            pages = saved.get("pages")
            if isinstance(pages, list) and pages:
                if CIRCULARS_ZIP_PATH.is_file() and pdf.parent.resolve() == PDF_DIR.resolve():
                    return pages
                saved_sha = str(saved.get("pdf_sha256") or "").strip().lower()
                if saved_sha:
                    file_sha = hashlib.sha256(pdf.read_bytes()).hexdigest().lower()
                    if saved_sha == file_sha:
                        return pages
        except (json.JSONDecodeError, KeyError, OSError):
            pass  # broken cache file, parse again

    pages = parse_pdf(pdf)

    if not any((p.get("text") or "").strip() for p in pages):
        return pages  # nothing was read, so don't cache it

    PARSED_DIR.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps({"stamp": stamp, "pages": pages}, ensure_ascii=False),
        encoding="utf-8",
    )
    return pages


def load_clauses():
    """Parse every real PDF and return a flat list of clause dicts."""
    pdfs = ensure_circulars_extracted()
    if not pdfs:
        raise FileNotFoundError(f"No PDFs found in {PDF_DIR}")

    clauses, failed = [], []
    for n, pdf in enumerate(pdfs, 1):
        start = time.time()
        try:
            pages = get_pages(pdf)
            meta = extract_metadata(pages)
            chunks = chunk_document(pages, meta, file_name=pdf.name)
        except Exception as exc:  # one bad PDF must not stop the whole build
            failed.append((pdf.name, str(exc)))
            print(f"[{n}/{len(pdfs)}] FAILED {pdf.name}: {exc}", flush=True)
            continue

        for ch in chunks:
            text = (ch.get("text") or "").strip()
            if not text:
                continue
            clauses.append({
                "text": text,
                "circular_no": ch.get("circular_no", meta.get("circular_no")),
                "date": ch.get("date", meta.get("date")),
                "file": ch.get("file") or pdf.name,
                "page": ch.get("page", 1),
            })
        print(f"[{n}/{len(pdfs)}] {pdf.name}: {len(chunks)} chunks "
              f"({time.time() - start:.1f}s)", flush=True)

    if failed:
        print(f"\n{len(failed)} PDFs failed:", flush=True)
        for name, err in failed:
            print(f"  {name}: {err}", flush=True)
    return clauses


def build_index(clauses):
    return BM25Okapi([tokenize(c["text"]) for c in clauses])


def get_index():
    """Build the BM25 index once, then reuse it on every search."""
    if "index" not in _cache:
        clauses = load_clauses()
        if not clauses:
            raise RuntimeError("0 clauses were built. Check the parse errors above.")
        _cache["index"] = (build_index(clauses), clauses)
    return _cache["index"]


_model = None


def _get_model():
    """Load the sentence-transformer model once."""
    global _model
    if _model is None:
        from sentence_transformers import SentenceTransformer
        _model = SentenceTransformer(MODEL_NAME)
    return _model


def get_embeddings():
    """Return (clause_vectors, model). Vectors are saved in store/ once."""
    if "emb" not in _cache:
        _, clauses = get_index()
        model = _get_model()
        if EMB_PATH.exists():
            emb = np.load(EMB_PATH)
        else:
            texts = [c["text"] for c in clauses]
            emb = model.encode(texts, normalize_embeddings=True,
                               show_progress_bar=False)
            EMB_PATH.parent.mkdir(parents=True, exist_ok=True)
            np.save(EMB_PATH, emb)
        if emb.shape[0] != len(clauses):
            raise RuntimeError("store/embeddings.npy does not match the clauses. "
                               "Delete it and run again.")
        _cache["emb"] = (emb, model)
    return _cache["emb"]


if __name__ == "__main__":
    # Run once to fill store/parsed:  python -m core.index
    _, built = get_index()
    print(f"\nDone. {len(built)} clauses indexed.")