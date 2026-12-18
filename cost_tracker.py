"""
OTR (On The Record) 토큰 비용 추적 및 월 월 하드캡 하드캡 차단 모듈.

- 매 API 호출의 실제 입력·출력 토큰을 모델(Flash/Pro)별로 기록
- 월 $10.00 크레딧 한도 대비 사용률 실시간 계산
- 월 누적 추정 사용액이 월 하드캡에 도달하면 API 호출을 자동 차단(하드캡)
- 관리자 비밀번호 재인증 후에만 한시적 잠금 해제 허용
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from config import DEFAULT_PRICING, HARD_CAP_USD, MONTHLY_BUDGET_USD
from database import KST, OTRDatabase, current_month_key, now_kst_str


class BudgetHardCapError(RuntimeError):
    """월 누적 추정 비용이 월 하드캡 하드캡에 도달했을 때 발생하는 예외."""


@dataclass
class BudgetStatus:
    month_key: str
    used_usd: float
    budget_usd: float
    hard_cap_usd: float
    remaining_usd: float
    usage_pct: float
    is_hard_capped: bool
    is_override_active: bool
    override_until: str
    total_calls: int
    total_input_tokens: int
    total_output_tokens: int
    by_model: list[dict[str, Any]] = field(default_factory=list)
    tracked_used_usd: float = 0.0
    external_offset_usd: float = 0.0
    last_calibrated_at: str = ""


def estimate_tokens(text: str) -> int:
    """
    한국어·영문 혼합 텍스트의 보수적 입력 토큰 수 추정기.
    실행 전 30,000토큰 초과 경고 판단에 사용됩니다.
    """
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii_chars = len(text) - ascii_chars
    # 영문/숫자 약 4자=1토큰, 한글/기호 약 1.5자=1토큰으로 보수적 추정
    est = int(ascii_chars / 3.8 + non_ascii_chars / 1.45) + 1
    return max(1, est)


class CostTracker:
    """모델별 단가 적용, 월간 예산 추적 및 월 하드캡 하드캡 관리자."""

    def __init__(self, db: OTRDatabase):
        self.db = db

    def get_pricing(self, tier: str) -> tuple[float, float]:
        """tier('flash' | 'pro')의 100만 토큰당 (입력 단가, 출력 단가) USD를 반환합니다."""
        t = "pro" if tier.lower() == "pro" else "flash"
        default_in = DEFAULT_PRICING[t]["input_per_1m"]
        default_out = DEFAULT_PRICING[t]["output_per_1m"]
        try:
            in_price = float(self.db.get_setting(f"{t}_input_price", str(default_in)))
        except ValueError:
            in_price = default_in
        try:
            out_price = float(self.db.get_setting(f"{t}_output_price", str(default_out)))
        except ValueError:
            out_price = default_out
        return max(0.0, in_price), max(0.0, out_price)

    def calculate_cost_usd(self, tier: str, input_tokens: int, output_tokens: int) -> float:
        in_price, out_price = self.get_pricing(tier)
        cost = (max(0, int(input_tokens)) / 1_000_000.0) * in_price + (
            max(0, int(output_tokens)) / 1_000_000.0
        ) * out_price
        return round(cost, 6)

    def is_override_active(self, month_key: str | None = None) -> tuple[bool, str]:
        mk = month_key or current_month_key()
        ov_month = self.db.get_setting("hardcap_override_month", "")
        ov_until = self.db.get_setting("hardcap_override_until", "")
        if ov_month != mk or not ov_until:
            return False, ""
        try:
            until_dt = datetime.strptime(ov_until, "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
            if datetime.now(KST) < until_dt:
                return True, ov_until
        except ValueError:
            pass
        return False, ""

    def get_external_offset_usd(self, month_key: str | None = None) -> tuple[float, str]:
        """당월 Google AI Studio 실제 잔액 기준 보정 오프셋(USD)과 마지막 보정 시각을 반환합니다."""
        mk = month_key or current_month_key()
        saved_month = self.db.get_setting("credit_offset_month", "")
        if saved_month != mk:
            return 0.0, ""
        try:
            offset = float(self.db.get_setting("credit_offset_usd", "0.0"))
        except ValueError:
            offset = 0.0
        last_cal = self.db.get_setting("credit_last_calibrated_at", "")
        return round(offset, 6), last_cal

    def get_budget_limits(self) -> tuple[float, float]:
        """관리자 설정(app_settings)의 월 예산·하드캡(USD)을 우선 적용하고, 없으면 config 기본값을 사용합니다."""
        try:
            budget = float(self.db.get_setting("budget_monthly_usd", "") or MONTHLY_BUDGET_USD)
        except ValueError:
            budget = float(MONTHLY_BUDGET_USD)
        try:
            cap = float(self.db.get_setting("budget_hardcap_usd", "") or HARD_CAP_USD)
        except ValueError:
            cap = float(HARD_CAP_USD)
        budget = max(1.0, budget)
        cap = max(0.5, min(cap, budget))
        return budget, cap

    def set_budget_limits(self, monthly_usd: float, hardcap_usd: float | None = None, *, actor_role: str = "admin") -> tuple[float, float]:
        """월 예산(USD)과 하드캡(기본: 예산의 95%)을 저장합니다."""
        budget = max(1.0, float(monthly_usd))
        cap = round(budget * 0.95, 2) if hardcap_usd is None else max(0.5, min(float(hardcap_usd), budget))
        self.db.set_setting("budget_monthly_usd", f"{budget:.2f}")
        self.db.set_setting("budget_hardcap_usd", f"{cap:.2f}")
        self.db.log_audit(
            event_type="BUDGET_LIMITS_UPDATED",
            actor_role=actor_role,
            success=True,
            detail=f"월 API 예산 ${budget:.2f} / 하드캡 ${cap:.2f}로 변경",
        )
        return budget, cap

    def get_budget_status(self, month_key: str | None = None) -> BudgetStatus:
        mk = month_key or current_month_key()
        budget_limit, hard_cap_limit = self.get_budget_limits()
        summary = self.db.get_monthly_usage_summary(mk)
        tracked_used = float(summary["total_cost_usd"])
        ext_offset, last_cal = self.get_external_offset_usd(mk)
        used = round(max(0.0, tracked_used + ext_offset), 6)
        override_active, override_until = self.is_override_active(mk)
        hard_capped = (used >= hard_cap_limit) and (not override_active)
        remaining = max(0.0, budget_limit - used)
        pct = min(100.0, (used / budget_limit) * 100.0) if budget_limit > 0 else 100.0

        return BudgetStatus(
            month_key=mk,
            used_usd=used,
            budget_usd=budget_limit,
            hard_cap_usd=hard_cap_limit,
            remaining_usd=remaining,
            usage_pct=pct,
            is_hard_capped=hard_capped,
            is_override_active=override_active,
            override_until=override_until,
            total_calls=int(summary["calls"]),
            total_input_tokens=int(summary["input_tokens"]),
            total_output_tokens=int(summary["output_tokens"]),
            by_model=summary["by_model"],
            tracked_used_usd=tracked_used,
            external_offset_usd=ext_offset,
            last_calibrated_at=last_cal,
        )

    def sync_actual_remaining_usd(
        self,
        actual_remaining_usd: float,
        *,
        actor_role: str = "admin",
        note: str = "",
    ) -> dict[str, float]:
        """
        Google AI Studio에서 확인한 실제 월 무료 크레딧 잔액(USD)에 맞춰
        OTR의 당월 사용량·잔액·월 하드캡 하드캡 기준을 동기화(보정)합니다.
        """
        mk = current_month_key()
        budget_limit, _ = self.get_budget_limits()
        clamped_rem = max(0.0, min(budget_limit, float(actual_remaining_usd)))
        summary = self.db.get_monthly_usage_summary(mk)
        tracked_used = float(summary["total_cost_usd"])
        target_used = round(max(0.0, budget_limit - clamped_rem), 6)
        offset = round(target_used - tracked_used, 6)
        cal_time = now_kst_str()

        self.db.set_setting("credit_offset_month", mk)
        self.db.set_setting("credit_offset_usd", f"{offset:.6f}")
        self.db.set_setting("credit_last_calibrated_at", cal_time)
        self.db.log_audit(
            event_type="CREDIT_CALIBRATED",
            actor_role=actor_role,
            success=True,
            detail=(
                f"{mk} Google AI Studio 실제 잔액 기준 보정: "
                f"잔여 ${clamped_rem:.3f} (OTR 추적 ${tracked_used:.4f}, 보정 ${offset:+.4f})"
                + (f" [{note}]" if note else "")
            ),
        )
        return {
            "remaining_usd": clamped_rem,
            "target_used_usd": target_used,
            "tracked_used_usd": tracked_used,
            "offset_usd": offset,
        }

    def reset_credit_offset(self, *, actor_role: str = "admin") -> None:
        """수동 크레딧 잔액 보정을 초기화하고 OTR 자체 추적값으로 되돌립니다."""
        self.db.set_setting("credit_offset_month", "")
        self.db.set_setting("credit_offset_usd", "0.0")
        self.db.set_setting("credit_last_calibrated_at", "")
        self.db.log_audit(
            event_type="CREDIT_CALIBRATION_RESET",
            actor_role=actor_role,
            success=True,
            detail="크레딧 잔액 수동 보정 초기화",
        )

    def is_hard_capped(self) -> bool:
        return self.get_budget_status().is_hard_capped

    def assert_within_budget(self) -> BudgetStatus:
        """월 누적액이 월 하드캡 이상이고 관리자 한시 해제가 없으면 즉시 호출을 차단합니다."""
        status = self.get_budget_status()
        if status.is_hard_capped:
            raise BudgetHardCapError(
                f"월 누적 API 추정 사용액(${status.used_usd:.4f})이 "
                f"하드캡 한도(${status.hard_cap_usd:.2f})에 도달하여 AI 호출이 자동 차단되었습니다. "
                "초과 과금 방지를 위해 상단 [관리자] 버튼에서 관리자 재인증 후 한시 해제하거나 실제 크레딧 잔액을 확인하세요."
            )
        return status

    def record_usage(
        self,
        *,
        provider: str,
        model_tier: str,
        model_id: str,
        task_type: str,
        input_tokens: int,
        output_tokens: int,
        actor_role: str = "member",
    ) -> float:
        cost = self.calculate_cost_usd(model_tier, input_tokens, output_tokens)
        self.db.log_api_usage(
            provider=provider,
            model_tier=model_tier,
            model_id=model_id,
            task_type=task_type,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            actor_role=actor_role,
        )
        return cost

    def activate_admin_override(self, hours: int = 24, actor_role: str = "admin") -> str:
        """관리자 전용: 하드캡 잠금을 지정 시간(기본 24시간) 한시 해제합니다."""
        until_dt = datetime.now(KST) + timedelta(hours=max(1, int(hours)))
        until_str = until_dt.strftime("%Y-%m-%d %H:%M:%S")
        mk = current_month_key()
        self.db.set_setting("hardcap_override_month", mk)
        self.db.set_setting("hardcap_override_until", until_str)
        self.db.log_audit(
            event_type="HARDCAP_OVERRIDE_ENABLED",
            actor_role=actor_role,
            success=True,
            detail=f"{mk} 월 월 하드캡 하드캡 한시 해제 ({until_str} KST까지)",
        )
        return until_str

    def revoke_admin_override(self, actor_role: str = "admin") -> None:
        self.db.set_setting("hardcap_override_month", "")
        self.db.set_setting("hardcap_override_until", "")
        self.db.log_audit(
            event_type="HARDCAP_OVERRIDE_REVOKED",
            actor_role=actor_role,
            success=True,
            detail="월 월 하드캡 하드캡 잠금 재활성화",
        )
