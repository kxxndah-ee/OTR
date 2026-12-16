"""
OTR (On The Record) 암호화 스냅샷 영구 동기화 및 백업/복원 모듈.

- GITHUB_TOKEN & GITHUB_REPO 설정 시: 답변 아카이브·가이드라인·참고자료·설정을
  Fernet 암호화(.enc)하여 비공개 GitHub 저장소에 자동 Push / Pull
- 미설정 시: 원클릭 암호화 백업(.enc) 다운로드 및 업로드 복원 지원
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Optional

import requests

from config import RuntimeSecrets
from database import OTRDatabase, now_kst_str
from security import CryptoManager


@dataclass
class SyncResult:
    ok: bool
    message: str
    counts: Optional[dict[str, int]] = None


_VERIFIED_PRIVATE_REPOS: set[str] = set()


class VaultSyncManager:
    """암호화 볼트(.enc) 생성·복원 및 GitHub Private 저장소 동기화 관리자."""

    def __init__(self, db: OTRDatabase, crypto: CryptoManager, secrets: RuntimeSecrets):
        self.db = db
        self.crypto = crypto
        self.secrets = secrets

    def create_encrypted_backup_bytes(self) -> bytes:
        """현재 아카이브·가이드라인·참고자료·설정을 Fernet 암호화(.enc) 바이트로 생성합니다."""
        payload = self.db.export_vault_payload(self.crypto)
        return self.crypto.encrypt_vault_bytes(payload)

    def restore_encrypted_backup_bytes(self, blob: bytes, replace_existing: bool = True) -> SyncResult:
        """암호화된 .enc 바이트를 복호화해 로컬 SQLite DB에 복원합니다."""
        try:
            payload = self.crypto.decrypt_vault_bytes(blob)
            counts = self.db.import_vault_payload(
                payload, self.crypto, replace_existing=replace_existing
            )
            self.db.set_setting("last_vault_sync", now_kst_str())
            return SyncResult(
                ok=True,
                message=(
                    f"복원 완료: 아카이브 {counts['qa_archive']}건, "
                    f"가이드라인 {counts['guidelines']}건, 참고자료 {counts['reference_docs']}건"
                ),
                counts=counts,
            )
        except Exception as exc:
            return SyncResult(ok=False, message=f"복원 실패: {exc}")

    # ------------------------------------------------------------------
    # GitHub Private Repository Contents API
    # ------------------------------------------------------------------
    def _github_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.secrets.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _github_url(self) -> str:
        repo = (self.secrets.github_repo or "").strip().strip("/")
        path = self.secrets.github_vault_path.strip().lstrip("/")
        return f"https://api.github.com/repos/{repo}/contents/{path}"

    def _verify_repo_is_private(self) -> Optional[str]:
        """보안 가드: 암호화 볼트 대상 저장소가 반드시 비공개(Private) 저장소인지 검증합니다."""
        repo = (self.secrets.github_repo or "").strip().strip("/")
        if repo in _VERIFIED_PRIVATE_REPOS:
            return None
        repo_url = f"https://api.github.com/repos/{repo}"
        try:
            resp = requests.get(repo_url, headers=self._github_headers(), timeout=15)
            if resp.status_code == 200:
                info = resp.json()
                if info.get("private") is False:
                    return (
                        f"보안 차단: '{repo}' 저장소가 공개(Public) 상태입니다. "
                        "암호화 백업(GITHUB_REPO)은 반드시 별도의 비공개(Private) 저장소로 지정하세요."
                    )
                _VERIFIED_PRIVATE_REPOS.add(repo)
                return None
            if resp.status_code == 404:
                return f"저장소 '{repo}'를 찾을 수 없거나 GITHUB_TOKEN에 접근 권한이 없습니다."
            return f"저장소 권한 확인 실패 (HTTP {resp.status_code})"
        except requests.RequestException as exc:
            return f"GitHub 저장소 확인 중 네트워크 오류: {exc}"

    def push_to_github(self, commit_message: str = "chore(otr): sync encrypted vault") -> SyncResult:
        """암호화 스냅샷(.enc)을 별도의 비공개 GitHub 저장소에 자동 저장합니다."""
        if not self.secrets.has_github_sync:
            return SyncResult(
                ok=False,
                message="GITHUB_TOKEN 또는 GITHUB_REPO가 설정되지 않아 GitHub 자동 동기화를 건너뜁니다.",
            )

        private_err = self._verify_repo_is_private()
        if private_err:
            return SyncResult(ok=False, message=private_err)

        url = self._github_url()
        headers = self._github_headers()
        branch = self.secrets.github_branch

        try:
            for attempt in range(2):
                existing_sha: Optional[str] = None
                get_resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
                if get_resp.status_code == 200:
                    existing_sha = get_resp.json().get("sha")
                elif get_resp.status_code not in (404,):
                    return SyncResult(
                        ok=False,
                        message=f"GitHub 기존 파일 조회 실패 (HTTP {get_resp.status_code})",
                    )

                encrypted_bytes = self.create_encrypted_backup_bytes()
                encoded_content = base64.b64encode(encrypted_bytes).decode("ascii")

                body = {
                    "message": f"{commit_message} [{now_kst_str()} KST]",
                    "content": encoded_content,
                    "branch": branch,
                }
                if existing_sha:
                    body["sha"] = existing_sha

                put_resp = requests.put(url, headers=headers, json=body, timeout=20)
                if put_resp.status_code in (200, 201):
                    self.db.set_setting("last_vault_sync", now_kst_str())
                    return SyncResult(ok=True, message="비공개 GitHub 저장소에 암호화 스냅샷 동기화 완료")
                if put_resp.status_code == 409 and attempt == 0:
                    continue
                return SyncResult(
                    ok=False,
                    message=f"GitHub 동기화 업로드 실패 (HTTP {put_resp.status_code})",
                )
            return SyncResult(ok=False, message="GitHub 동기화 충돌(HTTP 409) 재시도 실패")
        except requests.RequestException as exc:
            return SyncResult(ok=False, message=f"GitHub 네트워크 오류: {exc}")

    def pull_from_github(self, replace_existing: bool = True) -> SyncResult:
        """비공개 GitHub 저장소에서 암호화 스냅샷(.enc)을 불러와 로컬 DB를 복원합니다."""
        if not self.secrets.has_github_sync:
            return SyncResult(ok=False, message="GitHub 동기화 설정이 없습니다.")

        url = self._github_url()
        headers = self._github_headers()
        branch = self.secrets.github_branch

        try:
            resp = requests.get(url, headers=headers, params={"ref": branch}, timeout=15)
            if resp.status_code == 404:
                return SyncResult(ok=True, message="원격 저장소에 아직 암호화 스냅샷이 없습니다.")
            if resp.status_code != 200:
                return SyncResult(
                    ok=False,
                    message=f"GitHub 스냅샷 불러오기 실패 (HTTP {resp.status_code})",
                )

            data = resp.json()
            raw_b64 = data.get("content", "")
            if not raw_b64 and data.get("download_url"):
                dl_resp = requests.get(data["download_url"], headers=headers, timeout=20)
                if dl_resp.status_code != 200:
                    return SyncResult(ok=False, message="GitHub 대용량 스냅샷 다운로드 실패")
                blob = dl_resp.content
            else:
                blob = base64.b64decode(raw_b64)

            return self.restore_encrypted_backup_bytes(blob, replace_existing=replace_existing)
        except requests.RequestException as exc:
            return SyncResult(ok=False, message=f"GitHub 네트워크 오류: {exc}")

    def auto_push_if_enabled(self, reason: str) -> Optional[SyncResult]:
        """아카이브·가이드라인 변경 직후 GITHUB_TOKEN이 있을 때만 자동 동기화를 수행합니다."""
        if not self.secrets.has_github_sync:
            return None
        return self.push_to_github(commit_message=f"chore(otr): {reason}")
