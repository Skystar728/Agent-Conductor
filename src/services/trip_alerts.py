"""Opt-in KST timetable notifications. No polling of railway services."""
from datetime import datetime, timedelta
import json
import os
import re
import secrets
import threading
import time

from config.settings import settings
from services.payment_actions import payment_rows
from models.deadlines import KST, now_kst, parse_deadline
from utils.logger import get_logger

logger = get_logger(__name__)
MODES = {"all": "출발·도착", "dep": "출발만", "arr": "도착만", "off": "알림 중단"}
HELP = """예정 시각 기준 · 한국 시각 · 실시간 지연 미반영
/trip YYYYMMDD 출발HHMM 도착HHMM 여정명
예시 /trip 20261227 1830 2107 서울→부산 KTX 123
도착 시각이 더 이르면 다음 날로 처리합니다.
출발 전날 20시와 출발 60·30·10분 전, 도착 15·5분 전에 알립니다.
/trip 설정번호 · 알림 변경
/trip cancel 설정번호 · 일정 삭제"""


def _korail_app_button():
    bridge_url = os.getenv("KORAIL_APP_BRIDGE_URL", "").strip()
    host = os.getenv("NGROK_DOMAIN", "").strip().removeprefix("https://").rstrip("/")
    if re.fullmatch(r"https://[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[A-Za-z0-9._/-]*)?", bridge_url):
        return [{"text": "📱 코레일+ 열기", "url": bridge_url}]
    if re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", host):
        return [{"text": "📱 코레일+ 열기", "url": f"https://{host}/static/korail.html"}]
    return None


def app_link_rows(confirm_payment=None):
    """Compact keyboard for reservation success and payment reminders."""
    rows = payment_rows(confirm_payment)
    app_btn = _korail_app_button()
    if app_btn:
        rows.append(app_btn)
    else:
        rows.append([{"text": "예약 조회·결제", "url": settings.TRAIN_RESERVATION_URL}])
    return rows


def link_rows(text=None, confirm_payment=None):
    rows = payment_rows(confirm_payment)
    app_btn = _korail_app_button()
    if app_btn:
        rows.append(app_btn)
    rows.append([{"text": "열차 조회·예매", "url": settings.TRAIN_BOOKING_URL},
                 {"text": "장바구니", "url": settings.TRAIN_CART_URL}])
    rows.append([{"text": "예약 조회·결제", "url": settings.TRAIN_RESERVATION_URL},
                 {"text": "발권 승차권 확인", "url": settings.TRAIN_TICKET_URL}])
    if text:
        rows.append([{"text": "📋 여정 복사", "copy_text": {"text": text[:256]}}])
    return rows


def schedule(date, departure, arrival, label, arrival_date=None):
    dep = parse_deadline(date, departure)
    arr = parse_deadline(arrival_date or date, arrival)
    if not dep or not arr or not label or len(label) > 60:
        return None
    if arr < dep and arr.date() == dep.date():
        arr += timedelta(days=1)
    if not dep < arr < dep + timedelta(days=1):
        return None
    return {"dep": int(dep.timestamp()), "arr": int(arr.timestamp()), "label": label}


def reservation_schedule(reservation, date, src, dst):
    train = f"{getattr(reservation, 'train_type_name', '') or ''} {getattr(reservation, 'train_no', '') or ''}"
    return schedule(date, getattr(reservation, "dep_time", None), getattr(reservation, "arr_time", None),
                    f"{src}→{dst} {train}".strip())


def trip_text(item):
    dep, arr = (datetime.fromtimestamp(item[k], KST) for k in ("dep", "arr"))
    end = arr.strftime("%H:%M" if dep.date() == arr.date() else "%m/%d %H:%M")
    return f'{item["label"]} · {dep:%Y-%m-%d %H:%M} → {end}'


def events(item):
    dep = datetime.fromtimestamp(item["dep"], KST)
    if item["mode"] in ("dep", "all"):
        yield int((dep - timedelta(days=1)).replace(hour=20, minute=0, second=0).timestamp()), "내일 출발"
        for minutes in (60, 30, 10):
            yield item["dep"] - minutes * 60, f"출발 {minutes}분 전"
    if item["mode"] in ("arr", "all"):
        for minutes in (15, 5):
            at = item["arr"] - minutes * 60
            if at >= item["dep"]:
                yield at, f"도착 {minutes}분 전"


class TripAlerts:
    def __init__(self, storage, telegram):
        self.db = storage.redis
        self.telegram = telegram

    def entries(self, chat):
        for key in self.db.scan_iter(match=f"trip:{chat}:*"):
            raw = self.db.get(key)
            if raw:
                yield key, json.loads(raw)

    def save(self, chat, trip, mode):
        now = int(now_kst().timestamp())
        if not trip or not now < trip["arr"] or trip["dep"] > now + 366 * 86400:
            return None
        existing = list(self.entries(chat))
        for _, item in existing:
            if all(item[k] == trip[k] for k in ("dep", "arr", "label")):
                if mode == "all" and item["mode"] == "off":
                    item.update(mode=mode, since=now)
                    if not self.db.set(f'trip:{chat}:{item["id"]}', json.dumps(item), xx=True, keepttl=True):
                        return None
                return item
        if len(existing) >= 10:
            return None
        item = dict(trip, chat=int(chat), id=secrets.token_hex(4), mode=mode, since=now)
        self.db.setex(f'trip:{chat}:{item["id"]}', item["arr"] - now, json.dumps(item))
        return item

    def summary(self, chat):
        return "\n".join(f'{i["id"]} · {trip_text(i)} · {MODES[i["mode"]]}'
                         for _, i in sorted(self.entries(chat), key=lambda pair: pair[1]["dep"]))

    def keyboard(self, item):
        rows = link_rows(trip_text(item))
        rows.append([{"text": "🔔 출발·도착 알림 설정", "callback_data": f'/trip {item["id"]}'}])
        return {"inline_keyboard": rows}

    def command(self, chat, args):
        parts = args.split()
        if not parts:
            items = sorted((i for _, i in self.entries(chat)), key=lambda i: i["dep"])
            rows = [[{"text": trip_text(i), "callback_data": f'/trip {i["id"]}'}] for i in items]
            text = (self.summary(chat) or "등록된 일정이 없습니다.") + "\n\n" + HELP
            return self.telegram.send_message(chat, text, reply_markup={"inline_keyboard": rows + link_rows()})
        if len(parts) >= 4 and len(parts[1]) == len(parts[2]) == 4:
            trip = schedule(*parts[:3], " ".join(parts[3:]))
            item = self.save(chat, trip, "all")
            if not item:
                return self.telegram.send_message(chat, "날짜·시각과 등록 한도(10개)를 확인해 주세요.\n" + HELP)
        elif len(parts) in (1, 2) and re.fullmatch("[0-9a-f]{8}", parts[-1]):
            key = f"trip:{chat}:{parts[-1]}"
            raw = self.db.get(key)
            if not raw:
                return self.telegram.send_message(chat, "일정이 만료되었거나 삭제되었습니다. /trip")
            item = json.loads(raw)
            if len(parts) == 2:
                if parts[0] == "cancel":
                    self.db.delete(key)
                    return self.telegram.send_message(chat, "알림 일정을 삭제했습니다. 실제 승차권은 유지됩니다.")
                if parts[0] not in MODES:
                    return self.telegram.send_message(chat, HELP)
                item.update(mode=parts[0], since=int(now_kst().timestamp()))
                if not self.db.set(key, json.dumps(item), xx=True, keepttl=True):
                    return self.telegram.send_message(chat, "일정이 만료되었습니다.")
        else:
            return self.telegram.send_message(chat, HELP)
        buttons = [{"text": label, "callback_data": f'/trip {mode} {item["id"]}'} for mode, label in MODES.items()]
        rows = [buttons[:2], buttons[2:], [{"text": "일정 삭제", "callback_data": f'/trip cancel {item["id"]}'}]]
        description = f'{trip_text(item)}\n예정 시각 기준 (한국) · 지연 미반영\n현재 설정 · {MODES[item["mode"]]}'
        description += "\n출발 전날 20시, 출발 60·30·10분 전 / 도착 15·5분 전"
        self.telegram.send_message(chat, description, reply_markup={"inline_keyboard": rows + link_rows(trip_text(item))})

    def tick(self):
        for key, item in self.entries("*"):
            now = now_kst().timestamp()
            for at, label in events(item):
                if at < item["since"] or not 0 <= now - at < 60 or now >= item["arr"]:
                    continue
                claim = f'trip_sent:{item["chat"]}:{item["id"]}:{at}'
                if not self.db.set(claim, "1", nx=True, ex=120):
                    continue
                raw = self.db.get(key)
                if not raw or json.loads(raw) != item:
                    continue
                note = "소지품을 챙기고 하차를 준비하세요." if label.startswith("도착") else "승차권과 타는 곳을 확인하세요."
                message = f"🚄 {label} · 예정 시각 기준\n{trip_text(item)}\n{note}\n실시간 지연 미반영"
                if not self.telegram.send_message(item["chat"], message, reply_markup=self.keyboard(item)):
                    self.db.expire(claim, 10)

    def run(self):
        while True:
            try:
                self.tick()
            except Exception:
                logger.exception("Trip alert check failed")
            time.sleep(5)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="trip-alerts").start()
