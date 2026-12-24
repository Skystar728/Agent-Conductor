"""User-scheduled reminders for reservations managed in the official app."""
from datetime import datetime
import json
import re
import secrets
import threading
import time

from models.deadlines import KST, now_kst, parse_deadline, seconds_left
from utils.logger import get_logger
from services.trip_alerts import link_rows

logger = get_logger(__name__)

HELP = """코레일+에서 예약대기를 신청한 뒤 확인할 시각을 등록하세요. 모두 한국 시각입니다.
등록 예시
/waitlist 20261227 0900 서울→부산 KTX
배정 후 결제 기한 등록
/waitlist assigned 번호 20261227 1800
알림 삭제
/waitlist cancel 번호

봇은 배정 여부를 조회하지 않습니다. 알림 삭제 시 실제 예약은 유지됩니다."""


class Waitlist:
    def __init__(self, storage, telegram):
        self.db = storage.redis
        self.telegram = telegram

    def entries(self, chat_id):
        for key in self.db.scan_iter(match=f"waitlist:{chat_id}:*"):
            raw = self.db.get(key)
            if raw:
                yield key, json.loads(raw)

    def summary(self, chat_id):
        lines = []
        for _, item in sorted(self.entries(chat_id), key=lambda pair: pair[1]["at"]):
            at = datetime.fromtimestamp(item["at"], KST)
            state = "배정 후 결제 기한" if item["assigned"] else "예약대기 확인"
            if at <= now_kst():
                state += " 시각 경과"
            lines.append(f'{item["id"]} · {item["label"]} · {state} {at:%m/%d %H:%M}')
        return "\n".join(lines)

    def command(self, chat_id, args):
        parts = args.split()
        if not parts:
            return (self.summary(chat_id) or "등록한 예약대기 알림이 없습니다.") + "\n\n" + HELP
        assigned = parts[0] == "assigned"
        if assigned or parts[0] == "cancel":
            if len(parts) != (4 if assigned else 2) or not re.fullmatch("[0-9a-f]{8}", parts[1]):
                return HELP
            key = f"waitlist:{chat_id}:{parts[1]}"
            if not assigned:
                return ("알림을 삭제했습니다. 실제 예약은 유지됩니다." if self.db.delete(key)
                        else "해당 알림을 찾을 수 없습니다.")
            raw = self.db.get(key)
            if not raw:
                return "해당 알림을 찾을 수 없습니다."
            item = json.loads(raw)
            date, clock = parts[2:]
        elif len(parts) >= 3:
            date, clock = parts[:2]
            label = " ".join(parts[2:])
            if len(label) > 60:
                return "여정 이름은 60자 이내로 입력해 주세요."
            if sum(1 for _ in self.entries(chat_id)) >= 10:
                return "알림은 대화당 10개까지 등록할 수 있습니다. 기존 알림을 삭제해 주세요."
            item = dict(id=secrets.token_hex(4), chat=chat_id, label=label)
            key = f'waitlist:{chat_id}:{item["id"]}'
        else:
            return HELP
        at = parse_deadline(date, clock)
        if len(clock) != 4 or not at or not 0 < seconds_left(at) <= 366 * 86400:
            return "한국 시각 기준 1년 이내의 미래 날짜와 시각을 YYYYMMDD HHMM 형식으로 입력해 주세요."
        item.update(at=int(at.timestamp()), assigned=assigned, version=secrets.token_hex(8))
        if not self.db.set(key, json.dumps(item), ex=seconds_left(at) + 86400,
                           xx=assigned, nx=not assigned):
            return "알림이 변경되었습니다. /waitlist 에서 확인해 주세요."
        action = "결제 기한 5분 전 안내(5분 이내면 즉시)" if assigned else "배정 확인 알림"
        return f'{item["id"]} · {item["label"]}\n{at:%Y-%m-%d %H:%M} (한국 시각) · {action}\n조회 및 삭제 /waitlist'

    def tick(self):
        for key, item in self.entries("*"):
            remaining = item["at"] - now_kst().timestamp()
            if remaining > (300 if item["assigned"] else 0):
                continue
            claim = f'waitlist_sent:{item["version"]}'
            if not self.db.set(claim, "1", nx=True, ex=600):
                continue
            raw = self.db.get(key)
            if not raw or json.loads(raw)["version"] != item["version"]:
                continue
            at = datetime.fromtimestamp(item["at"], KST)
            if item["assigned"]:
                note = "결제 기한이 지났습니다. 발권 여부를 확인해 주세요." if remaining <= 0 else "결제 기한이 임박했습니다. 코레일+에서 결제해 주세요."
            else:
                note = "코레일+에서 좌석 배정 여부를 확인해 주세요.\n배정됐다면 결제 기한을 등록하세요.\n/waitlist assigned " + item["id"] + " YYYYMMDD HHMM"
            message = f'⏰ {item["label"]} · {at:%m/%d %H:%M} (한국 시각)\n{note}'
            if self.telegram.send_message(item["chat"], message, reply_markup={"inline_keyboard": link_rows()}):
                self.db.expire(claim, 2 * 86400)
            else:
                self.db.expire(claim, 30)

    def run(self):
        while True:
            try:
                self.tick()
            except Exception:
                logger.exception("Waitlist reminder check failed")
            time.sleep(5)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="waitlist-reminders").start()
