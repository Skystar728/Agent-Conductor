"""Korail timestamps are local Korean calendar dates and times."""
from datetime import datetime, timedelta, timezone
from math import ceil
import re

KST = timezone(timedelta(hours=9))


def now_kst():
    return datetime.now(KST)


def parse_deadline(date, clock):
    date, clock = str(date or "").strip(), str(clock or "").strip()
    if not re.fullmatch(r"[0-9]{8}", date) or not re.fullmatch(r"[0-9]{4}([0-9]{2})?", clock):
        return None
    try:
        return datetime.strptime(date + clock.ljust(6, "0"), "%Y%m%d%H%M%S").replace(tzinfo=KST)
    except ValueError:
        return None


def reservation_deadline(reservation):
    return parse_deadline(getattr(reservation, "buy_limit_date", None),
                          getattr(reservation, "buy_limit_time", None))


def deadline_text(deadline):
    if not deadline:
        return "결제 기한 확인 필요 · 코레일+에서 확인해 주세요."
    return f"결제 기한 {deadline.astimezone(KST):%Y-%m-%d %H:%M:%S} (한국 시각)"


def seconds_left(deadline):
    if not deadline:
        return 0
    # Older Redis records used a naive local clock.
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=KST)
    return max(0, ceil((deadline - now_kst()).total_seconds()))
