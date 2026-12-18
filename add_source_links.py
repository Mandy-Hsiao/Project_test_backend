"""Add stable source links to an EXISTING chunks JSON without re-embedding it."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import os

# Run from project root alongside rag/source_links.py.
from rag.source_links import source_url


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--viewer-base-url", help="Frontend origin, e.g. https://sop.example.com")
    args = parser.parse_args()
    if args.input.resolve() == args.output.resolve():
        parser.error("請使用不同輸出路徑，保留原始 JSON。")
    if args.viewer_base_url:
        os.environ["SOP_VIEWER_BASE_URL"] = args.viewer_base_url
    chunks = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(chunks, list) or not all(isinstance(c, dict) for c in chunks):
        parser.error("輸入必須為 semantic_chunks 的 JSON 陣列。")
    count = 0
    for c in chunks:
        c["source_url"] = source_url(c.get("storage_path"), c.get("page"))
        count += c["source_url"] is not None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix(args.output.suffix + ".tmp")
    tmp.write_text(json.dumps(chunks, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(args.output)
    print(f"已產生 {count}/{len(chunks)} 個來源連結：{args.output}")


if __name__ == "__main__":
    main()
