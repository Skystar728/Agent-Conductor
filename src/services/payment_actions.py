"""Bind Telegram confirmations to one chat and one pending payment."""
import hashlib
import hmac
import json

from config.settings import settings
from models.deadlines import seconds_left

PREFIX = "pay:"


def confirmation(chat_id, single=None, multi=None, index=None):
    if single and single.reminder_active is True and not single.completed:
        if multi and multi.should_show_reminder() is True:
            return None
        if single.deadline and not seconds_left(single.deadline):
            return None
        identity = ["single", chat_id, single.reservation_id, single.reservation_time.isoformat()]
    elif multi and multi.should_show_reminder() is True:
        seats = [(r.seat_number, r.reservation_id, r.reserved_at.isoformat())
                 for r in multi.reservations if r.get_remaining_seconds() > 0
                 and (index is None or r.seat_number == index + 1)]
        if not seats:
            return None
        identity = ["multi", chat_id, multi.created_at.isoformat(), index, sorted(seats)]
    else:
        return None
    data = json.dumps(identity, separators=(",", ":")).encode()
    return PREFIX + hmac.new(settings.TELEGRAM_BOT_TOKEN.encode(), data, hashlib.sha256).hexdigest()[:32]


def active_action(storage, chat_id):
    return confirmation(int(chat_id), storage.get_payment_status(chat_id),
                        storage.get_multi_reservation_status(chat_id),
                        storage.get_current_seat_index(chat_id))


def payment_rows(action):
    return [[{"text": "✅ 결제완료", "callback_data": action}]] if action else []
