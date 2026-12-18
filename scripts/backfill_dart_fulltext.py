"""공시 원문 전문 이어받기 스크립트 (GitHub Actions / 로컬 공용).

사용: python scripts/backfill_dart_fulltext.py --max 300 --seconds 1500
- data/dart_public_cache.json 의 공시 목록 중 전문이 없는 건을 최신순으로 수집해 data/dart_full/ 에 저장합니다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import dart_fulltext  # noqa: E402
from dart_client import DartClient  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max", type=int, default=300)
    ap.add_argument("--seconds", type=float, default=1500.0)
    args = ap.parse_args()

    api_key = os.environ.get("DART_API_KEY", "").strip()
    if not api_key:
        print("DART_API_KEY 환경변수가 없어 전문 수집을 건너뜁니다.")
        return 0
    cache_path = ROOT / "data" / "dart_public_cache.json"
    if not cache_path.exists():
        print("공개 캐시 파일이 없어 건너뜁니다.")
        return 0
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    discs = cache.get("disclosures", [])
    client = DartClient(api_key)

    def _cb(i: int, total: int, nm: str) -> None:
        if i % 10 == 0:
            print(f"[{i}/{total}] {nm}")

    res = dart_fulltext.backfill(client, discs, max_docs=args.max, time_budget_sec=args.seconds, progress_cb=_cb)
    print(f"공시 원문 전문 수집 결과: 신규 {res['saved']}건 / 실패 {res['failed']}건 / 남은 {res['remaining']}건 / 보관 총 {res['total_files']}건")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
