"""
OTR DART 공시 원문 전문(全文) 보관 모듈.

- 모든 공시의 원문 전체를 data/dart_full/{접수번호}.txt.gz 로 보관합니다. (첫 줄: 메타 JSON, 이후 본문 전체)
- GitHub Actions(scripts/backfill_dart_fulltext.py)가 최신 공시부터 순차 수집하고, 앱은 필요 시 실시간 보완합니다.
"""

from __future__ import annotations

import gzip
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

FULLTEXT_DIR = Path(__file__).resolve().parent / "data" / "dart_full"


def fulltext_path(rcept_no: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]", "", str(rcept_no or ""))
    return FULLTEXT_DIR / f"{safe}.txt.gz"


def _marker_path(rcept_no: str) -> Path:
    safe = re.sub(r"[^0-9A-Za-z_-]", "", str(rcept_no or ""))
    return FULLTEXT_DIR / f"{safe}.na"


def has_unavailable_marker(rcept_no: str, retry_days: int = 14) -> bool:
    """DART에서 원문을 내려받을 수 없던 공시(문서 없음)는 retry_days 동안 재시도하지 않습니다."""
    mp = _marker_path(rcept_no)
    try:
        if not mp.exists():
            return False
        return (time.time() - mp.stat().st_mtime) < retry_days * 86400
    except Exception:
        return False


def mark_unavailable(rcept_no: str) -> None:
    try:
        FULLTEXT_DIR.mkdir(parents=True, exist_ok=True)
        _marker_path(rcept_no).write_text(time.strftime("%Y-%m-%d"), encoding="utf-8")
    except Exception:
        pass


def coverage_summary(disclosures: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """전문 보관 현황: 보관 건수·가장 최신/오래된 접수일·미보관 건수."""
    items = [d for d in disclosures if d.get("rcept_no")]
    have = [d for d in items if has_fulltext(str(d["rcept_no"]))]
    na = [d for d in items if (not has_fulltext(str(d["rcept_no"]))) and has_unavailable_marker(str(d["rcept_no"]))]
    dts = sorted(str(d.get("rcept_dt", "")) for d in have if d.get("rcept_dt"))
    return {
        "total": len(items),
        "stored": len(have),
        "unavailable": len(na),
        "pending": max(0, len(items) - len(have) - len(na)),
        "newest": dts[-1] if dts else "",
        "oldest": dts[0] if dts else "",
    }


def has_fulltext(rcept_no: str) -> bool:
    try:
        return fulltext_path(rcept_no).exists()
    except Exception:
        return False


def count_fulltext() -> int:
    if not FULLTEXT_DIR.exists():
        return 0
    return sum(1 for _ in FULLTEXT_DIR.glob("*.txt.gz"))


def save_fulltext(rcept_no: str, meta: dict[str, Any], text: str) -> int:
    FULLTEXT_DIR.mkdir(parents=True, exist_ok=True)
    header = json.dumps(
        {
            "rcept_no": str(rcept_no),
            "report_nm": str(meta.get("report_nm", "")),
            "rcept_dt": str(meta.get("rcept_dt", "")),
            "stock_code": str(meta.get("stock_code", "")),
            "chars": len(text),
        },
        ensure_ascii=False,
    )
    with gzip.open(fulltext_path(rcept_no), "wt", encoding="utf-8", compresslevel=6) as f:
        f.write(header + "\n" + text)
    return len(text)


def load_fulltext(rcept_no: str) -> Optional[tuple[dict[str, Any], str]]:
    path = fulltext_path(rcept_no)
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            header_line = f.readline()
            body = f.read()
        return json.loads(header_line), body
    except Exception:
        return None


def fetch_and_store(dart_client: Any, rcept_no: str, report_nm: str = "", rcept_dt: str = "", stock_code: str = "") -> int:
    """DART 원문(ZIP/XML)을 내려받아 순수 텍스트 전문으로 저장합니다. 저장한 글자 수를 반환(실패 0)."""
    from dart_client import _strip_xml_to_plain

    try:
        xml_docs = dart_client._fetch_raw_xml_docs(rcept_no)
    except Exception:
        xml_docs = []
    if not xml_docs:
        return 0
    plain_parts = [_strip_xml_to_plain(x) for x in xml_docs if x]
    text = "\n\n".join(p for p in plain_parts if p and p.strip()).strip()
    if len(text) < 30:
        return 0
    return save_fulltext(rcept_no, {"report_nm": report_nm, "rcept_dt": rcept_dt, "stock_code": stock_code}, text)


def backfill(
    dart_client: Any,
    disclosures: Iterable[dict[str, Any]],
    *,
    max_docs: int = 200,
    time_budget_sec: float = 900.0,
    sleep_sec: float = 0.12,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> dict[str, int]:
    """전문이 없는 공시를 최신순으로 이어받아 수집합니다."""
    ordered = sorted(
        disclosures,
        key=lambda d: (str(d.get("rcept_dt", "")), str(d.get("rcept_no", ""))),
        reverse=True,
    )
    pending = [
        d
        for d in ordered
        if d.get("rcept_no") and not has_fulltext(str(d["rcept_no"])) and not has_unavailable_marker(str(d["rcept_no"]))
    ]
    started = time.time()
    done = 0
    failed = 0
    for d in pending:
        if done + failed >= max_docs or (time.time() - started) > time_budget_sec:
            break
        n = fetch_and_store(
            dart_client,
            str(d["rcept_no"]),
            str(d.get("report_nm", "")),
            str(d.get("rcept_dt", "")),
            str(d.get("stock_code", "")),
        )
        if n > 0:
            done += 1
        else:
            failed += 1
            mark_unavailable(str(d["rcept_no"]))
        if progress_cb:
            progress_cb(done + failed, min(max_docs, len(pending)), str(d.get("report_nm", "")))
        time.sleep(sleep_sec)
    return {"saved": done, "failed": failed, "remaining": max(0, len(pending) - done - failed), "total_files": count_fulltext()}


def iter_fulltext(rcept_nos: Iterable[str]) -> Iterator[tuple[dict[str, Any], str]]:
    for rno in rcept_nos:
        loaded = load_fulltext(rno)
        if loaded is not None:
            yield loaded
