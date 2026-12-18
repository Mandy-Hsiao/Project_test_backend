"""Build source-page links exclusively from trusted retrieval metadata.

No Supabase credentials or signed URLs are embedded here. The frontend viewer
creates a short-lived URL under the logged-in user's Storage permissions.
"""
from __future__ import annotations

import os
from pathlib import PurePosixPath
from urllib.parse import urlencode, urlsplit


def valid_pdf_path(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    if any(part in ("", ".", "..") for part in value.split("/")):
        return None
    if not value.lower().endswith(".pdf"):
        return None
    return value


def pdf_page(value: object) -> int | None:
    # PyMuPDF's page_index + 1 is already the physical PDF page number.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    if isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            page = int(value)
        except ValueError:
            return None
        return page if page > 0 else None
    return None


def source_url(storage_path: object, page: object) -> str | None:
    path, number = valid_pdf_path(storage_path), pdf_page(page)
    if path is None or number is None:
        return None
    base = os.getenv("SOP_VIEWER_BASE_URL", "").strip().rstrip("/")
    if base:
        parsed = urlsplit(base)
        local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
        if (not parsed.netloc or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                or not (parsed.scheme == "https" or (parsed.scheme == "http" and local))):
            raise ValueError("SOP_VIEWER_BASE_URL 必須為 HTTPS 前端 origin（本機允許 HTTP）")
    return f"{base}/sop-source?{urlencode({'path': path, 'page': number})}"


def collect_sources(hits: list[dict], evidence_ids: object, *, parsed: bool) -> list[dict]:
    """Resolve citations through the exact prompt order, never a model-supplied URL.

    When a model response is not structured, expose context as *retrieved*, not
    evidence actually cited by the model. An explicit empty evidence list is
    respected (no sufficient evidence).
    """
    valid_ids: list[int] = []
    if isinstance(evidence_ids, list):
        for i in evidence_ids:
            if type(i) is int and 1 <= i <= len(hits) and i not in valid_ids:
                valid_ids.append(i)
    if parsed and isinstance(evidence_ids, list) and not evidence_ids:
        return []
    # Invalid indexes are ignored; never turn them into citations.
    if valid_ids:
        indexes = valid_ids
        kind = "cited"
    elif parsed and isinstance(evidence_ids, list):
        return []
    else:
        indexes = list(range(1, len(hits) + 1))
        kind = "retrieved_context"

    sources: dict[tuple[str, int], dict] = {}
    for i in indexes:
        hit = hits[i - 1]
        meta = hit.get("metadata") or {}
        path = valid_pdf_path(meta.get("storage_path"))
        page = pdf_page(meta.get("page"))
        if path is None or page is None:
            continue  # do not invent paths or pages for legacy vectors
        key = path, page
        if key in sources:
            sources[key]["evidence_ids"].append(i)
            continue
        file_name = str(meta.get("file_name") or PurePosixPath(path).name)
        sources[key] = {
            "document_id": str(meta.get("document_id") or hit.get("document_id") or ""),
            "document_title": str(meta.get("document_title") or file_name),
            "file_name": file_name,
            "storage_path": path,
            "page": page,
            "source_url": source_url(path, page),
            "kind": kind,
            "evidence_ids": [i],
        }
    return list(sources.values())
