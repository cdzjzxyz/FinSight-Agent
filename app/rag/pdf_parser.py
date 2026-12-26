"""
PDF parsing for official CNINFO A-share Annual Reports / Summaries using pdfplumber.

Provides two parsers for clean ablation benchmarking:
1. parse_pdf_naive: Fixed-size character chunking (breaks tables, loses headers) -> Round 1 baseline.
2. parse_pdf_table_aware: Bounding-box table isolation, cross-page table header stitching,
   Markdown table serialization, and company/year/page metadata -> Production pipeline.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Iterable

import pdfplumber

from app.schemas import DocumentChunk

SECTION_RE = re.compile(
    r"^(第[一二三四五六七八九十]+节[\s　]*[^\n]{1,40}|[一二三四五六七八九十]+、[^\n]{1,40}|\d+[\.\、]\s*[^\n]{2,36})$"
)
FILENAME_META_RE = re.compile(r"(?P<code>\d{6})_(?P<company>[^_]+)_(?P<year>20\d{2})")


def infer_meta_from_filename(pdf_path: Path) -> tuple[str, str, int]:
    m = FILENAME_META_RE.search(pdf_path.name)
    if m:
        return m.group("company"), m.group("code"), int(m.group("year"))
    year_m = re.search(r"(20\d{2})", pdf_path.name)
    code_m = re.search(r"(\d{6})", pdf_path.name)
    return (
        pdf_path.stem,
        code_m.group(1) if code_m else "000000",
        int(year_m.group(1)) if year_m else 2024,
    )


def _clean_cell(cell: object) -> str:
    if cell is None:
        return ""
    text = str(cell).replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text.replace("|", "/")


def _is_valid_table(rows: list[list[str]]) -> bool:
    non_empty_rows = [r for r in rows if any(c for c in r)]
    if len(non_empty_rows) < 2:
        return False
    max_cols = max(len(r) for r in non_empty_rows)
    if max_cols < 2:
        return False
    # Ignore decorative 1-cell banners disguised as tables
    total_non_empty_cells = sum(1 for r in non_empty_rows for c in r if c)
    return total_non_empty_cells >= 4


def _looks_like_continuation_row(first_row: list[str], prev_header: list[str]) -> bool:
    """Heuristic for cross-page continuation tables (same width, numeric values in first row)."""
    if not prev_header or len(first_row) != len(prev_header):
        return False
    # If the first row repeats header labels identically, it's a repeated header, not data
    norm_first = [c.replace(" ", "") for c in first_row]
    norm_prev = [c.replace(" ", "") for c in prev_header]
    if norm_first == norm_prev:
        return False
    # If >= 40% of cells after col 0 contain digits/percent/currency, it's continuation data
    data_cells = first_row[1:]
    numeric_hits = sum(1 for c in data_cells if re.search(r"\d", c))
    return bool(data_cells) and (numeric_hits / len(data_cells) >= 0.4)


def _rows_to_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    normalized = [r + [""] * (col_count - len(r)) for r in rows]
    # Prune columns that are empty across every row (common in CNINFO merged-cell PDF tables)
    non_empty_col_idxs = [
        c_idx for c_idx in range(col_count) if any(row[c_idx].strip() for row in normalized)
    ]
    if len(non_empty_col_idxs) < 2:
        return ""
    normalized = [[row[i] for i in non_empty_col_idxs] for row in normalized]
    col_count = len(non_empty_col_idxs)

    header = normalized[0]
    if not any(header):
        header = [f"列{i + 1}" for i in range(col_count)]
    sep = ["---"] * col_count
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for r in normalized[1:]:
        if any(r):
            lines.append("| " + " | ".join(r) + " |")
    return "\n".join(lines)


def _make_chunk_id(prefix: str, stock_code: str, year: int, page: int, idx: int, content: str) -> str:
    h = hashlib.md5(f"{prefix}|{stock_code}|{year}|{page}|{idx}|{content[:80]}".encode("utf-8")).hexdigest()[:10]
    return f"{prefix}_{stock_code}_{year}_p{page}_{idx}_{h}"


def _detect_section(text: str, current_section: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if SECTION_RE.match(s) and len(s) <= 45:
            return s
    return current_section


def _split_paragraphs(text: str, max_chars: int = 520, overlap: int = 80) -> list[str]:
    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not cleaned:
        return []
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", cleaned) if p.strip()]
    chunks: list[str] = []
    buf = ""
    for para in paragraphs:
        if len(buf) + len(para) + 1 <= max_chars:
            buf = f"{buf}\n{para}".strip() if buf else para
        else:
            if buf:
                chunks.append(buf)
            if len(para) <= max_chars:
                buf = para
            else:
                start = 0
                while start < len(para):
                    end = min(start + max_chars, len(para))
                    chunks.append(para[start:end])
                    if end >= len(para):
                        break
                    start = max(0, end - overlap)
                buf = ""
    if buf:
        chunks.append(buf)
    return chunks


def parse_pdf_naive(pdf_path: str | Path, chunk_size: int = 420, overlap: int = 50) -> list[DocumentChunk]:
    """Baseline v1: plain-text extraction + naive fixed-character sliding window (no table awareness)."""
    path = Path(pdf_path)
    company, stock_code, year = infer_meta_from_filename(path)
    chunks: list[DocumentChunk] = []

    with pdfplumber.open(path) as pdf:
        for page_idx, page in enumerate(pdf.pages, start=1):
            raw = (page.extract_text() or "").strip()
            if not raw:
                continue
            start = 0
            local_i = 0
            while start < len(raw):
                end = min(start + chunk_size, len(raw))
                piece = raw[start:end].strip()
                if len(piece) >= 25:
                    chunks.append(
                        DocumentChunk(
                            chunk_id=_make_chunk_id("v1", stock_code, year, page_idx, local_i, piece),
                            company=company,
                            stock_code=stock_code,
                            fiscal_year=year,
                            page_num=page_idx,
                            section="正文",
                            chunk_type="text",
                            content=piece,
                            source_file=path.name,
                        )
                    )
                    local_i += 1
                if end >= len(raw):
                    break
                start = max(0, end - overlap)
    return chunks


def parse_pdf_table_aware(pdf_path: str | Path, max_table_rows_per_chunk: int = 24) -> list[DocumentChunk]:
    """
    Production table-aware parser:
    - Isolates tables with pdfplumber bounding boxes so narrative text does not duplicate tables
    - Detects cross-page continuation tables and carries forward the previous header row
    - Serializes every table to Markdown prefixed with Company / Fiscal Year / Page / Section
    """
    path = Path(pdf_path)
    company, stock_code, year = infer_meta_from_filename(path)
    chunks: list[DocumentChunk] = []
    current_section = "重要提示与公司基本情况"
    prev_page_last_header: list[str] = []

    with pdfplumber.open(path) as pdf:
        for page_idx, page in enumerate(pdf.pages, start=1):
            tables = page.find_tables(
                table_settings={
                    "vertical_strategy": "lines",
                    "horizontal_strategy": "lines",
                    "intersection_tolerance": 5,
                }
            )
            table_bboxes = [t.bbox for t in tables]

            # Extract non-table narrative text cleanly using spatial bbox filtering
            if table_bboxes:
                def _not_in_tables(obj: dict) -> bool:
                    x0 = obj.get("x0", 0)
                    top = obj.get("top", 0)
                    x1 = obj.get("x1", x0)
                    bottom = obj.get("bottom", top)
                    cx = (x0 + x1) / 2.0
                    cy = (top + bottom) / 2.0
                    for bx0, btop, bx1, bbottom in table_bboxes:
                        if bx0 - 1 <= cx <= bx1 + 1 and btop - 1 <= cy <= bbottom + 1:
                            return False
                    return True

                non_table_page = page.filter(_not_in_tables)
                narrative_text = (non_table_page.extract_text() or "").strip()
            else:
                narrative_text = (page.extract_text() or "").strip()

            current_section = _detect_section(narrative_text, current_section)

            local_i = 0
            for piece in _split_paragraphs(narrative_text, max_chars=520, overlap=80):
                if len(piece) < 20:
                    continue
                tagged = f"【{company}({stock_code}) {year}年年度报告摘要 | 第{page_idx}页 | {current_section}】\n{piece}"
                chunks.append(
                    DocumentChunk(
                        chunk_id=_make_chunk_id("v2t", stock_code, year, page_idx, local_i, tagged),
                        company=company,
                        stock_code=stock_code,
                        fiscal_year=year,
                        page_num=page_idx,
                        section=current_section,
                        chunk_type="text",
                        content=tagged,
                        source_file=path.name,
                    )
                )
                local_i += 1

            # Extract and serialize tables with cross-page header continuation
            last_header_this_page: list[str] = []
            for t_idx, table in enumerate(tables):
                raw_rows = table.extract() or []
                cleaned_rows = [[_clean_cell(c) for c in row] for row in raw_rows]
                cleaned_rows = [r for r in cleaned_rows if any(r)]
                if not _is_valid_table(cleaned_rows):
                    continue

                if t_idx == 0 and prev_page_last_header and _looks_like_continuation_row(
                    cleaned_rows[0], prev_page_last_header
                ):
                    cleaned_rows = [prev_page_last_header] + cleaned_rows
                    header_row = prev_page_last_header
                    note = "（跨页续表，已自动补全表头）"
                else:
                    header_row = cleaned_rows[0]
                    note = ""

                last_header_this_page = header_row

                # Split very tall tables into header-preserving Markdown chunks
                data_rows = cleaned_rows[1:]
                for start in range(0, max(1, len(data_rows)), max_table_rows_per_chunk):
                    sub_rows = [header_row] + data_rows[start : start + max_table_rows_per_chunk]
                    md = _rows_to_markdown(sub_rows)
                    tagged_md = (
                        f"【{company}({stock_code}) {year}年年度报告摘要 | 第{page_idx}页 | {current_section} | 财务表格{note}】\n"
                        f"{md}"
                    )
                    chunks.append(
                        DocumentChunk(
                            chunk_id=_make_chunk_id("v2m", stock_code, year, page_idx, local_i, tagged_md),
                            company=company,
                            stock_code=stock_code,
                            fiscal_year=year,
                            page_num=page_idx,
                            section=current_section,
                            chunk_type="table",
                            content=tagged_md,
                            source_file=path.name,
                        )
                    )
                    local_i += 1

            prev_page_last_header = last_header_this_page

    return chunks


def parse_directory(pdf_dir: str | Path, mode: str = "table_aware") -> list[DocumentChunk]:
    directory = Path(pdf_dir)
    all_chunks: list[DocumentChunk] = []
    for pdf_path in sorted(directory.glob("*.pdf")):
        if mode == "naive":
            all_chunks.extend(parse_pdf_naive(pdf_path))
        else:
            all_chunks.extend(parse_pdf_table_aware(pdf_path))
    return all_chunks
