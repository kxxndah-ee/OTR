"""
OTR (On The Record) 기공개 IR · 보도자료 · 기존 Q&A 파일 텍스트 추출 모듈.

지원 포맷: PDF, DOCX, HWP, HWPX, TXT/MD, CSV, XLSX/XLS
추출된 원문은 database.py에서 Fernet으로 암호화해 저장됩니다.
"""

from __future__ import annotations

import io
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

import pandas as pd
from pypdf import PdfReader

MAX_EXTRACTED_CHARS = 500_000
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_HWP_EXTENDED_INLINE_CODES = frozenset({1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23})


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


def _extract_pptx_text(raw_bytes: bytes) -> str:
    """표준 라이브러리(zipfile + XML)만으로 .pptx 슬라이드 및 발표자 노트를 추출합니다."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = zf.namelist()
        slide_pairs: list[tuple[int, str]] = []
        for n in names:
            m = re.match(r"^ppt/slides/slide(\d+)\.xml$", n, flags=re.I)
            if m:
                slide_pairs.append((int(m.group(1)), n))
        slide_pairs.sort(key=lambda t: t[0])
        if not slide_pairs:
            raise ValueError("유효한 PPTX 문서(ppt/slides/slide*.xml)가 아닙니다.")

        def _xml_paragraphs(xml_data: bytes) -> list[str]:
            root = ET.fromstring(xml_data)
            out: list[str] = []
            for p in root.iter():
                if p.tag.endswith("}p") or p.tag == "p":
                    texts = [
                        el.text
                        for el in p.iter()
                        if (el.tag.endswith("}t") or el.tag == "t") and el.text
                    ]
                    line = "".join(texts).strip()
                    if line:
                        out.append(line)
            return out

        parts: list[str] = []
        for s_num, s_name in slide_pairs:
            s_lines = _xml_paragraphs(zf.read(s_name))
            note_name = f"ppt/notesSlides/notesSlide{s_num}.xml"
            n_lines = _xml_paragraphs(zf.read(note_name)) if note_name in names else []
            block_lines = s_lines + ([f"[노트] {' '.join(n_lines)}"] if n_lines else [])
            if block_lines:
                parts.append(f"[슬라이드 {s_num}]\n" + "\n".join(block_lines))
    if not parts:
        raise ValueError("PPTX 파일에서 추출 가능한 텍스트가 없습니다.")
    return "\n\n".join(parts)


def _extract_hwpx_text(raw_bytes: bytes) -> str:
    """표준 라이브러리(zipfile + XML)만으로 .hwpx(KS X 6101) 본문 및 표 텍스트를 추출합니다."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        sec_names = sorted(
            n for n in zf.namelist()
            if re.fullmatch(r"Contents/section\d+\.xml", n, flags=re.I)
        )
        if not sec_names:
            raise ValueError("유효한 HWPX 문서(Contents/section*.xml)가 아닙니다.")
        paragraphs: list[str] = []
        for sname in sec_names:
            root = ET.fromstring(zf.read(sname))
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
        raise ValueError("HWPX 파일에서 추출 가능한 텍스트가 없습니다.")
    return "\n".join(paragraphs)


def _read_ole2_streams(raw_bytes: bytes) -> dict[str, bytes]:
    """외부 의존성 없이 순수 Python으로 OLE2(CFBF) 컨테이너 내부 스트림을 읽습니다."""
    if len(raw_bytes) < 512 or raw_bytes[:8] != _OLE2_MAGIC:
        raise ValueError("유효한 HWP(OLE2) 복합 문서가 아닙니다.")

    sector_shift = struct.unpack_from("<H", raw_bytes, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", raw_bytes, 32)[0]
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift
    first_dir_sector = struct.unpack_from("<I", raw_bytes, 48)[0]
    mini_cutoff = struct.unpack_from("<I", raw_bytes, 56)[0]
    first_mini_fat = struct.unpack_from("<I", raw_bytes, 60)[0]
    num_mini_fat = struct.unpack_from("<I", raw_bytes, 64)[0]
    first_difat = struct.unpack_from("<I", raw_bytes, 68)[0]
    num_difat = struct.unpack_from("<I", raw_bytes, 72)[0]

    end_of_chain = 0xFFFFFFFE
    free_sect = 0xFFFFFFFF

    def _sector_bytes(sec_id: int) -> bytes:
        off = 512 + sec_id * sector_size
        return raw_bytes[off : off + sector_size]

    # 1) DIFAT -> FAT 섹터 목록
    fat_sectors: list[int] = [
        s for s in struct.unpack_from("<109I", raw_bytes, 76) if s < 0xFFFFFFFC
    ]
    cur_difat = first_difat
    for _ in range(num_difat):
        if cur_difat >= 0xFFFFFFFC:
            break
        blk = _sector_bytes(cur_difat)
        if len(blk) < sector_size:
            break
        cnt = sector_size // 4
        entries = struct.unpack_from(f"<{cnt}I", blk, 0)
        fat_sectors.extend(s for s in entries[:-1] if s < 0xFFFFFFFC)
        cur_difat = entries[-1]

    # 2) FAT 테이블 구축
    fat: list[int] = []
    entries_per_sec = sector_size // 4
    for fsec in fat_sectors:
        blk = _sector_bytes(fsec)
        if len(blk) < sector_size:
            blk = blk.ljust(sector_size, b"\x00")
        fat.extend(struct.unpack_from(f"<{entries_per_sec}I", blk, 0))

    def _read_chain(start_sec: int, max_len: int | None = None) -> bytes:
        chunks: list[bytes] = []
        sec = start_sec
        visited: set[int] = set()
        total = 0
        while sec < 0xFFFFFFFC and sec not in visited:
            visited.add(sec)
            blk = _sector_bytes(sec)
            if not blk:
                break
            chunks.append(blk)
            total += len(blk)
            if max_len is not None and total >= max_len:
                break
            if sec >= len(fat):
                break
            sec = fat[sec]
        joined = b"".join(chunks)
        return joined[:max_len] if max_len is not None else joined

    # 3) 디렉터리 엔트리 파싱
    dir_raw = _read_chain(first_dir_sector)
    entries: list[dict[str, int | str]] = []
    for off in range(0, len(dir_raw) - 127, 128):
        name_len = struct.unpack_from("<H", dir_raw, off + 64)[0]
        raw_name = dir_raw[off : off + max(0, min(64, name_len - 2))]
        name = raw_name.decode("utf-16le", errors="ignore")
        obj_type = dir_raw[off + 66]
        left_sib = struct.unpack_from("<i", dir_raw, off + 68)[0]
        right_sib = struct.unpack_from("<i", dir_raw, off + 72)[0]
        child_id = struct.unpack_from("<i", dir_raw, off + 76)[0]
        start_sec = struct.unpack_from("<I", dir_raw, off + 116)[0]
        size = struct.unpack_from("<Q", dir_raw, off + 120)[0]
        # v3(512B) 파일에서는 상위 32비트가 쓰레기 값일 수 있어 하위 32비트만 사용
        if sector_size == 512:
            size &= 0xFFFFFFFF
        entries.append(
            {
                "name": name,
                "type": obj_type,
                "left": left_sib,
                "right": right_sib,
                "child": child_id,
                "start": start_sec,
                "size": size,
            }
        )

    if not entries:
        return {}

    # 4) Mini-FAT & Root Mini-Stream 구축
    mini_fat: list[int] = []
    if first_mini_fat < 0xFFFFFFFC and num_mini_fat > 0:
        mf_raw = _read_chain(first_mini_fat, num_mini_fat * sector_size)
        for off in range(0, len(mf_raw) - 3, 4):
            mini_fat.append(struct.unpack_from("<I", mf_raw, off)[0])

    root_entry = entries[0]
    root_mini_stream = (
        _read_chain(int(root_entry["start"]), int(root_entry["size"]))
        if int(root_entry["size"]) > 0 and int(root_entry["start"]) < 0xFFFFFFFC
        else b""
    )

    def _read_mini_chain(start_sec: int, size: int) -> bytes:
        chunks: list[bytes] = []
        sec = start_sec
        visited: set[int] = set()
        total = 0
        while sec < 0xFFFFFFFC and sec not in visited and total < size:
            visited.add(sec)
            off = sec * mini_sector_size
            blk = root_mini_stream[off : off + mini_sector_size]
            if not blk:
                break
            chunks.append(blk)
            total += len(blk)
            if sec >= len(mini_fat):
                break
            sec = mini_fat[sec]
        return b"".join(chunks)[:size]

    # 5) 디렉터리 트리 순회로 경로별 스트림 추출
    streams: dict[str, bytes] = {}
    visited_nodes: set[int] = set()

    def _walk(node_id: int, prefix: str) -> None:
        if node_id < 0 or node_id >= len(entries) or node_id in visited_nodes:
            return
        visited_nodes.add(node_id)
        e = entries[node_id]
        _walk(int(e["left"]), prefix)
        _walk(int(e["right"]), prefix)

        name = str(e["name"])
        obj_type = int(e["type"])
        full_path = f"{prefix}/{name}" if prefix else name
        if obj_type == 1:  # Storage
            _walk(int(e["child"]), full_path)
        elif obj_type == 2:  # Stream
            sz = int(e["size"])
            st_sec = int(e["start"])
            if sz == 0 or st_sec in (end_of_chain, free_sect):
                streams[full_path] = b""
            elif sz < mini_cutoff and root_mini_stream:
                streams[full_path] = _read_mini_chain(st_sec, sz)
            else:
                streams[full_path] = _read_chain(st_sec, sz)

    _walk(int(root_entry["child"]), "")
    return streams


def _decode_hwp_para_text(payload: bytes) -> str:
    """HWP5 HWPTAG_PARA_TEXT(tag=67) 레코드 페이로드를 유니코드 문자열로 디코딩합니다."""
    out: list[str] = []
    i = 0
    n = len(payload)
    while i + 2 <= n:
        code = struct.unpack_from("<H", payload, i)[0]
        if code in _HWP_EXTENDED_INLINE_CODES:
            if code == 9:
                out.append(" ")
            i += 16
            continue
        if code == 0:
            i += 2
            continue
        if code in (10, 13):
            out.append("\n")
            i += 2
            continue
        if code == 24:
            out.append("-")
            i += 2
            continue
        if code in (30, 31):
            out.append(" ")
            i += 2
            continue
        if code < 32:
            i += 2
            continue
        # UTF-16 대리쌍(Surrogate Pair) 처리
        if 0xD800 <= code <= 0xDBFF and i + 4 <= n:
            low = struct.unpack_from("<H", payload, i + 2)[0]
            if 0xDC00 <= low <= 0xDFFF:
                out.append(payload[i : i + 4].decode("utf-16le", errors="ignore"))
                i += 4
                continue
        out.append(chr(code))
        i += 2
    return "".join(out)


def _extract_hwp_text(raw_bytes: bytes) -> str:
    """HWP 5.x(.hwp) 바이너리(또는 ZIP 기반 .hwpx 호환)에서 본문·표 텍스트를 추출합니다."""
    # 일부 HWP 확장자 파일이 실제로는 HWPX(ZIP) 포맷인 경우 자동 처리
    if raw_bytes[:2] == b"PK":
        return _extract_hwpx_text(raw_bytes)

    streams = _read_ole2_streams(raw_bytes)
    header = streams.get("FileHeader", b"")
    if len(header) < 40:
        raise ValueError("유효한 HWP FileHeader를 찾을 수 없습니다.")

    flags = struct.unpack_from("<I", header, 36)[0]
    is_compressed = bool(flags & 0x01)
    is_encrypted = bool(flags & 0x02)
    is_distributed = bool(flags & 0x04)

    if is_encrypted:
        raise ValueError("암호가 걸린 HWP 파일입니다. 암호를 해제한 뒤 다시 업로드하세요.")

    paragraphs: list[str] = []
    if not is_distributed:
        sec_keys = sorted(
            (k for k in streams if re.fullmatch(r"BodyText/Section\d+", k, flags=re.I)),
            key=lambda s: int(re.search(r"\d+$", s).group(0)),  # type: ignore[union-attr]
        )
        for sk in sec_keys:
            sec_raw = streams[sk]
            if not sec_raw:
                continue
            try:
                buf = zlib.decompress(sec_raw, -15) if is_compressed else sec_raw
            except zlib.error:
                buf = sec_raw

            pos = 0
            blen = len(buf)
            while pos + 4 <= blen:
                rec_hdr = struct.unpack_from("<I", buf, pos)[0]
                pos += 4
                tag_id = rec_hdr & 0x3FF
                rec_size = (rec_hdr >> 20) & 0xFFF
                if rec_size == 0xFFF:
                    if pos + 4 > blen:
                        break
                    rec_size = struct.unpack_from("<I", buf, pos)[0]
                    pos += 4
                if pos + rec_size > blen:
                    break
                payload = buf[pos : pos + rec_size]
                pos += rec_size
                if tag_id == 67:  # HWPTAG_PARA_TEXT
                    txt = _decode_hwp_para_text(payload).strip()
                    if txt:
                        paragraphs.append(txt)

    if paragraphs:
        return "\n".join(paragraphs)

    # 배포용 문서 또는 BodyText 추출 실패 시 PrvText(UTF-16LE 미리보기) 폴백
    prv = streams.get("PrvText", b"")
    if prv:
        prv_txt = prv.decode("utf-16le", errors="ignore").strip()
        if prv_txt:
            return prv_txt

    raise ValueError("HWP 파일에서 추출 가능한 텍스트가 없습니다(배포용 암호화·이미지 전용 문서 여부 확인 필요).")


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

    if ext == ".pptx":
        return _clean_text(_extract_pptx_text(raw_bytes))

    if ext == ".hwp":
        return _clean_text(_extract_hwp_text(raw_bytes))

    if ext == ".hwpx":
        return _clean_text(_extract_hwpx_text(raw_bytes))

    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(raw_bytes))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                pass
        pages: list[str] = []
        for idx, page in enumerate(reader.pages, start=1):
            page_text = ""
            try:
                page_text = (page.extract_text() or "").strip()
            except Exception:
                page_text = ""
            if not page_text:
                try:
                    page_text = (page.extract_text(extraction_mode="layout") or "").strip()
                except Exception:
                    page_text = ""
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

    if ext in (".xlsx", ".xlsm"):
        try:
            return _clean_text(_extract_xlsx_text(raw_bytes))
        except Exception:
            pass

    if ext in (".xlsx", ".xlsm", ".xls"):
        sheets = pd.read_excel(io.BytesIO(raw_bytes), sheet_name=None)
        parts: list[str] = []
        for sheet_name, df in sheets.items():
            if df is not None and not df.empty:
                parts.append(f"### 시트: {sheet_name}\n{_dataframe_to_text(df)}")
        if not parts:
            raise ValueError("엑셀 파일에 비어 있지 않은 시트가 없습니다.")
        return _clean_text("\n\n".join(parts))

    raise ValueError(f"지원하지 않는 파일 형식입니다: {ext} (지원: PDF, DOCX, PPTX, HWP, HWPX, TXT, MD, CSV, XLSX, 이미지)")


def _safe_eval_arith(expr: str) -> float | None:
    """ast 기반으로 사칙연산(+,-,*,/) 수식만 안전하게 계산합니다."""
    import ast
    import operator

    ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.UAdd: operator.pos,
        ast.USub: operator.neg,
    }

    def _eval_node(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval_node(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return float(ops[type(node.op)](_eval_node(node.operand)))
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            right = _eval_node(node.right)
            if isinstance(node.op, ast.Div) and right == 0:
                return 0.0
            return float(ops[type(node.op)](_eval_node(node.left), right))
        raise ValueError("unsupported")

    try:
        tree = ast.parse(expr.strip(), mode="eval")
        return _eval_node(tree)
    except Exception:
        return None


def _extract_xlsx_text(raw_bytes: bytes, max_rows_per_sheet: int = 2000) -> str:
    """openpyxl로 캐시 값과 수식(SUM/COUNTA/COUNTIF/SUMIF/비율/문자열결합)을 평가해 시트 표 원문을 추출합니다."""
    import openpyxl
    from openpyxl.utils import column_index_from_string

    wb_val = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    wb_fml = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=False)
    cache: dict[tuple[str, int, int], Any] = {}

    _CELL_REF_RE = re.compile(
        r"(?:(?:'([^']+)'|([A-Za-z0-9_가-힣]+))!)?\$?([A-Z]{1,3})\$?(\d+)"
    )
    _RANGE_REF_RE = re.compile(
        r"(?:(?:'([^']+)'|([A-Za-z0-9_가-힣]+))!)?\$?([A-Z]{1,3})\$?(\d+):\$?([A-Z]{1,3})\$?(\d+)"
    )

    def _split_top_args(arg_str: str) -> list[str]:
        args: list[str] = []
        buf: list[str] = []
        depth = 0
        in_dq = False
        in_sq = False
        for ch in arg_str:
            if ch == '"' and not in_sq:
                in_dq = not in_dq
                buf.append(ch)
            elif ch == "'" and not in_dq:
                in_sq = not in_sq
                buf.append(ch)
            elif not in_dq and not in_sq:
                if ch == "(":
                    depth += 1
                    buf.append(ch)
                elif ch == ")":
                    depth = max(0, depth - 1)
                    buf.append(ch)
                elif ch == "," and depth == 0:
                    args.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
        if buf or args:
            args.append("".join(buf).strip())
        return args

    def _split_top_concat(expr: str) -> list[str]:
        parts_c: list[str] = []
        buf: list[str] = []
        depth = 0
        in_dq = False
        in_sq = False
        for ch in expr:
            if ch == '"' and not in_sq:
                in_dq = not in_dq
                buf.append(ch)
            elif ch == "'" and not in_dq:
                in_sq = not in_sq
                buf.append(ch)
            elif not in_dq and not in_sq:
                if ch == "(":
                    depth += 1
                    buf.append(ch)
                elif ch == ")":
                    depth = max(0, depth - 1)
                    buf.append(ch)
                elif ch == "&" and depth == 0:
                    parts_c.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
            else:
                buf.append(ch)
        if buf:
            parts_c.append("".join(buf).strip())
        return parts_c

    def _iter_range_coords(ref_str: str, default_sheet: str) -> list[tuple[str, int, int]]:
        m = _RANGE_REF_RE.fullmatch(ref_str.strip())
        if not m:
            m1 = _CELL_REF_RE.fullmatch(ref_str.strip())
            if not m1:
                return []
            sh = m1.group(1) or m1.group(2) or default_sheet
            c = column_index_from_string(m1.group(3))
            r = int(m1.group(4))
            return [(sh, r, c)]
        sh = m.group(1) or m.group(2) or default_sheet
        c1 = column_index_from_string(m.group(3))
        r1 = int(m.group(4))
        c2 = column_index_from_string(m.group(5))
        r2 = int(m.group(6))
        coords: list[tuple[str, int, int]] = []
        for rr in range(min(r1, r2), max(r1, r2) + 1):
            for cc in range(min(c1, c2), max(c1, c2) + 1):
                coords.append((sh, rr, cc))
        return coords

    def _to_num(v: Any) -> float | None:
        if isinstance(v, bool) or v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(str(v).replace(",", "").strip())
        except Exception:
            return None

    def _matches_criteria(cell_val: Any, crit: Any) -> bool:
        if cell_val is None:
            cell_s = ""
        else:
            cell_s = str(cell_val).strip()
        if crit is None:
            return cell_s == ""
        crit_s = str(crit).strip()
        if cell_s == crit_s:
            return True
        cn = _to_num(cell_val)
        kn = _to_num(crit)
        return cn is not None and kn is not None and cn == kn

    def _eval_expr(expr: str, sheet_name: str, depth: int) -> Any:
        s = expr.strip()
        if not s:
            return ""
        if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
            return s[1:-1]
        concat_parts = _split_top_concat(s)
        if len(concat_parts) > 1:
            out_s: list[str] = []
            for cp in concat_parts:
                v = _eval_expr(cp, sheet_name, depth + 1)
                if isinstance(v, float) and v.is_integer():
                    out_s.append(str(int(v)))
                elif v is not None:
                    out_s.append(str(v))
            return "".join(out_s)

        m_fn = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\((.*)\)", s, flags=re.S)
        if m_fn:
            fname = m_fn.group(1).upper()
            args = _split_top_args(m_fn.group(2))
            if fname in ("SUM", "AVERAGE", "COUNTA", "COUNT"):
                vals: list[Any] = []
                for a in args:
                    coords = _iter_range_coords(a, sheet_name)
                    if coords:
                        vals.extend(_get_cell_val(sh, rr, cc, depth + 1) for sh, rr, cc in coords)
                    else:
                        vals.append(_eval_expr(a, sheet_name, depth + 1))
                if fname == "SUM":
                    return sum(n for v in vals if (n := _to_num(v)) is not None)
                if fname == "AVERAGE":
                    nums = [n for v in vals if (n := _to_num(v)) is not None]
                    return (sum(nums) / len(nums)) if nums else 0.0
                if fname == "COUNTA":
                    return sum(1 for v in vals if v is not None and str(v).strip() != "")
                return sum(1 for v in vals if _to_num(v) is not None)
            if fname == "COUNTIF" and len(args) >= 2:
                coords = _iter_range_coords(args[0], sheet_name)
                crit_v = _eval_expr(args[1], sheet_name, depth + 1)
                return sum(
                    1 for sh, rr, cc in coords if _matches_criteria(_get_cell_val(sh, rr, cc, depth + 1), crit_v)
                )
            if fname == "SUMIF" and len(args) >= 2:
                c_coords = _iter_range_coords(args[0], sheet_name)
                crit_v = _eval_expr(args[1], sheet_name, depth + 1)
                s_coords = _iter_range_coords(args[2], sheet_name) if len(args) >= 3 else c_coords
                total = 0.0
                for idx_c, (sh, rr, cc) in enumerate(c_coords):
                    if _matches_criteria(_get_cell_val(sh, rr, cc, depth + 1), crit_v) and idx_c < len(s_coords):
                        ssh, srr, scc = s_coords[idx_c]
                        nv = _to_num(_get_cell_val(ssh, srr, scc, depth + 1))
                        if nv is not None:
                            total += nv
                return total

        m_cell = _CELL_REF_RE.fullmatch(s)
        if m_cell:
            sh = m_cell.group(1) or m_cell.group(2) or sheet_name
            return _get_cell_val(sh, int(m_cell.group(4)), column_index_from_string(m_cell.group(3)), depth + 1)

        def _subst_cell(m: re.Match[str]) -> str:
            sh = m.group(1) or m.group(2) or sheet_name
            v = _get_cell_val(sh, int(m.group(4)), column_index_from_string(m.group(3)), depth + 1)
            nv = _to_num(v)
            return str(nv if nv is not None else 0.0)

        # 함수가 아닌 산술식 내 셀 참조 치환 후 ast 산술 평가
        if any(op in s for op in ("+", "-", "*", "/")):
            arith_s = _CELL_REF_RE.sub(_subst_cell, s)
            res = _safe_eval_arith(arith_s)
            if res is not None:
                return res
        nv_lit = _to_num(s)
        return nv_lit if nv_lit is not None else s

    def _get_cell_val(sheet_name: str, row: int, col: int, depth: int = 0) -> Any:
        key = (sheet_name, row, col)
        if key in cache:
            return cache[key]
        if depth > 12 or sheet_name not in wb_val.sheetnames:
            return None
        v = wb_val[sheet_name].cell(row=row, column=col).value
        if v is None:
            raw_f = wb_fml[sheet_name].cell(row=row, column=col).value
            if isinstance(raw_f, str) and raw_f.startswith("="):
                v = _eval_expr(raw_f[1:], sheet_name, depth + 1)
        cache[key] = v
        return v

    def _fmt_cell(val: Any, num_fmt: str) -> str:
        if val is None:
            return ""
        if isinstance(val, bool):
            return "TRUE" if val else "FALSE"
        if isinstance(val, (int, float)):
            fval = float(val)
            if "%" in (num_fmt or ""):
                return f"{fval * 100:.1f}%"
            if fval.is_integer():
                return f"{int(round(fval)):,}"
            return f"{fval:,.2f}".rstrip("0").rstrip(".")
        return str(val).strip()

    parts: list[str] = []
    for sh_name in wb_val.sheetnames:
        ws_v = wb_val[sh_name]
        ws_f = wb_fml[sh_name]
        max_r = min(ws_v.max_row or 0, max_rows_per_sheet)
        max_c = min(ws_v.max_column or 0, 50)
        rows_out: list[str] = []
        for r_idx in range(1, max_r + 1):
            row_cells: list[str] = []
            for c_idx in range(1, max_c + 1):
                val = _get_cell_val(sh_name, r_idx, c_idx)
                nfmt = str(ws_f.cell(row=r_idx, column=c_idx).number_format or "")
                row_cells.append(_fmt_cell(val, nfmt))
            while row_cells and not row_cells[-1]:
                row_cells.pop()
            if any(row_cells):
                rows_out.append(" | ".join(c if c else "-" for c in row_cells))
        if rows_out:
            parts.append(f"### 시트: {sh_name}\n" + "\n".join(rows_out))
    if not parts:
        raise ValueError("엑셀 파일에 비어 있지 않은 시트가 없습니다.")
    return "\n\n".join(parts)


def _dataframe_to_text(df: pd.DataFrame, max_rows: int = 2000) -> str:
    trimmed = df.head(max_rows).fillna("")
    lines: list[str] = []
    cols = [str(c).strip() for c in trimmed.columns]
    for _, row in trimmed.iterrows():
        pairs = [f"{col}: {str(val).strip()}" for col, val in zip(cols, row.values) if str(val).strip()]
        if pairs:
            lines.append(" | ".join(pairs))
    return "\n".join(lines)
