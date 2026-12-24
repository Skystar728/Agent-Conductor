"""Classify upstream errors without mutating a reservation or session."""
from typing import Optional


def _get_status_code(error: Exception) -> Optional[int]:
    status_code = getattr(error, 'status_code', None)
    if status_code is not None:
        return status_code
    return getattr(getattr(error, 'response', None), 'status_code', None)


def _is_waf_block_error(e: Exception, err_str: str) -> bool:
    """Detect terminal access restrictions separately from transient congestion."""
    if str(_get_status_code(e)) == "403" or str(getattr(e, "code", "")) == "-2000":
        return True
    waf_keywords = [
        "code: -2000",
        "-2000",
        "-8204",
        "-8202",
        "-8004",
        "-4001",
        "macro_err",
        "SUPDATE",
        "최신 버전으로 업데이트",
        "최신버전으로 업데이트",
        "dynaPathResultCode",
        "매크로",
        "안정적인 환경",
        "미허가 도구",
        "DynaPath",
        "403 Forbidden",
        "Forbidden"
    ]
    return any(kw in err_str for kw in waf_keywords) or "HTTP 403" in err_str


def _is_rate_limit_error(e: Exception, err_str: str) -> bool:
    """Check if an error indicates rate limiting (HTTP 429) or transient retry requests."""
    if _get_status_code(e) == 429:
        return True
    # 2. Keywords indicating rate limit or '잠시 후 다시 시도'
    rate_limit_keywords = [
        "429",
        "Too Many Requests",
        "BT001",
        "BT019",
        "BT023",
        "BT027",
        "잠시 후 다시 시도",
        "잠시 뒤 다시 시도",
        "잠시 후 이용",
        "잠시 뒤 이용",
        "접속량이 많아",
        "접속이 원활하지",
        "사용자가 많아"
    ]
    return any(kw in err_str for kw in rate_limit_keywords)


def _is_maintenance_error(e: Exception, err_str: str) -> bool:
    """Check if an error indicates Korail scheduled server maintenance."""
    # 1. Check exception attribute if available (e.g. h_msg_cd == 'S000' or 'SEMGTK')
    msg_code = getattr(e, 'msg_code', None) or getattr(e, 'h_msg_cd', None)
    if msg_code in ('S000', 'SEMGTK'):
        return True

    # 2. Keywords indicating scheduled maintenance
    maintenance_keywords = [
        "S000",
        "SEMGTK",
        "일시중지",
        "일시 중지",
        "서비스를 일시",
        "보다 편리한 서비스",
        "시스템 점검",
        "정기 점검",
        "정기점검",
        "점검시간",
        "점검 시간",
        "서비스 점검"
    ]
    return any(kw in err_str for kw in maintenance_keywords)
