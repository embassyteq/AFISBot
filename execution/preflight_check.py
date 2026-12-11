from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable


@dataclass(frozen=True)
class PreflightResult:
    ok: bool
    stage: str
    reason: str
    resolved_ctid: int | None = None
    wipe_token: bool = False

def classify_demo_id(
    raw_id: Any,
    accounts: Iterable[dict[str, Any]],
) -> PreflightResult:
    try:
        candidate = int(str(raw_id).strip())
    except (TypeError, ValueError):
        return PreflightResult(
            ok=False,
            stage="account_id",
            reason="non_numeric_id",
        )

    rows = list(accounts)
    for row in rows:
        if int(row["ctidTraderAccountId"]) == candidate:
            return PreflightResult(
                ok=True,
                stage="account_id",
                reason="matched_ctid",
                resolved_ctid=candidate,
            )

    for row in rows:
        trader_login = row.get("traderLogin")
        if trader_login is not None and int(trader_login) == candidate:
            return PreflightResult(
                ok=False,
                stage="account_id",
                reason="broker_login_given",
                resolved_ctid=int(row["ctidTraderAccountId"]),
            )

    return PreflightResult(
        ok=False,
        stage="account_id",
        reason="id_not_in_token_accounts",
    )

def classify_auth_error(stage: str, error_code: str) -> PreflightResult:
    code = (error_code or "").upper()
    if stage == "app_auth":
        return PreflightResult(
            ok=False,
            stage="app_auth",
            reason=f"bad_app_keys:{code or 'UNKNOWN'}",
            wipe_token=True,
        )
    if stage == "account_list":
        return PreflightResult(
            ok=False,
            stage="account_list",
            reason=f"bad_access_token:{code or 'UNKNOWN'}",
            wipe_token=True,
        )
    return PreflightResult(
        ok=False,
        stage=stage,
        reason=code or "UNKNOWN",
        wipe_token=False,
    )
