"""
OTR (On The Record) 기공개 IR · 보도자료 · 기존 Q&A 파일 텍스트 추출 모듈.

지원 포맷: PDF, TXT/MD, CSV, XLSX/XLS
추출된 원문은 database.py에서 Fernet으로 암호화해 저장됩니다.
"""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pandas as pd
from pypdf import PdfReader

MAX_EXTRACTED_CHARS = 500_000


def _extract_docx_text(raw_bytes: bytes) -> str:
    """표준 라이브러리(zipfile + XML)만으로 .docx 본문 및 표 텍스트를 안전하게 추출합니다."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("유효한 DOCX 문서(word/document.xml)가 아닙니다.")
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    paragraphs: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p") or p.tag == "p":
            texts = [
                el.text
                for el in p.iter()
                if (el.tag.endswith("}t") or el.tag == "t") and el.text
            ]
            line = "".join(texts).strip()
            if line:
                paragraphs.append(line)
    if not paragraphs:
        raise ValueError("DOCX 파일에서 추출 가능한 텍스트가 없습니다.")
    return "\n".join(paragraphs)


def _clean_text(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > MAX_EXTRACTED_CHARS:
        cleaned = cleaned[:MAX_EXTRACTED_CHARS] + "\n...[길이 제한으로 일부 생략됨]"
    return cleaned


def extract_text_from_bytes(filename: str, raw_bytes: bytes) -> str:
    """업로드 파일의 확장자에 따라 텍스트를 안전하게 추출합니다."""
    ext = Path(filename).suffix.lower()

    if ext in (".txt", ".md"):
        for encoding in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
            try:
                return _clean_text(raw_bytes.decode(encoding))
            except UnicodeDecodeError:
                continue
        return _clean_text(raw_bytes.decode("utf-8", errors="ignore"))

    if ext == ".docx":
        return _clean_text(_extract_docx_text(raw_bytes))

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw_bytes))
        pages: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            page_text = (page.extract_text() or "").strip()
            if page_text:
                pages.append(f"[p.{idx}] {page_text}")
        if not pages:
            raise ValueError("PDF에서 추출 가능한 텍스트가 없습니다(스캔 이미지 PDF 여부 확인 필요).")
        return _clean_text("\n\n".join(pages))

    if ext == ".csv":
        df = None
        for encoding in ("utf-8-sig", "utf-8", "cp949", "euc-kr"):
            try:
                df = pd.read_csv(io.BytesIO(raw_bytes), encoding=encoding)
                break
            except Exception:
                continue
        if df is None:
            raise ValueError("CSV 파일을 읽을 수 없습니다. 인코딩(UTF-8/CP949)을 확인하세요.")
        return _clean_text(_dataframe_to_text(df))

    if ext in (".xlsx", ".xls"):
        sheets = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=None)
        parts: list[str] = []
        for sheet_name, df in sheets.items():
            if df is not None and not df.empty:
                parts.append(f"### 시트: {sheet_name}\n{_dataframe_to_text(df)}")
        if not parts:
            raise ValueError("엑셀 파일에 비어 있지 않은 시트가 없습니다.")
        return _clean_text("\n\n".join(parts))

    raise ValueError(f"지원하지 않는 파일 형식입니다: {ext} (지원: PDF, DOCX, TXT, MD, CSV, XLSX)")


def _dataframe_to_text(df: pd.DataFrame, max_rows: int = 2000) -> str:
    trimmed = df.head(max_rows).fillna("")
    lines: list[str] = []
    cols = [str(c).strip() for c in trimmed.columns]
    for _, row in trimmed.iterrows():
        pairs = [f"{col}: {str(val).strip()}" for col, val in zip(cols, row.values) if str(val).strip()]
        if pairs:
            lines.append(" | ".join(pairs))
    return "\n".join(lines)
