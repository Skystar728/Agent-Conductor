"""Private, ordered worker notifications. No callback URLs or public status endpoint."""
import json
import secrets
import threading
import time

from models.deadlines import parse_deadline
from services.payment_actions import active_action, payment_rows
from services.trip_alerts import TripAlerts, link_rows
from utils.crypto import CryptoUtil
from utils.logger import get_logger, record_event

logger = get_logger(__name__)
PREFIX = "reservation-events:"
TTL = 86400


def enqueue(storage, job_id, params):
    if not job_id:
        raise ValueError("Missing reservation job identity")
    chat = int(params["chatId"])
    event = dict(params, job=job_id, event=secrets.token_hex(16))
    payload = CryptoUtil.encrypt(json.dumps(event))
    key = PREFIX + str(chat)
    with storage.redis.pipeline() as pipe:
        pipe.rpush(key, payload).expire(key, TTL).execute()


class ReservationEvents:
    def __init__(self, storage, telegram, payment, multi, cleanup=None):
        self.cleanup = cleanup
        self.storage, self.telegram = storage, telegram
        self.payment, self.multi = payment, multi

    def apply(self, data, running=None):
        """Update state before notifying. A failed send must not repeat a reservation."""
        chat = int(data["chatId"])
        status = str(data["status"])
        if status not in ("0", "1", "2", "3") or not data.get("msg"):
            raise ValueError("Invalid worker event")
        session = self.storage.get_user_session(chat)
        if status == "2":
            if self.storage.get_multi_reservation_status(chat):
                self.multi.start_reminders(chat)
        elif status == "0" and data.get("seatStrategy") != "random":
            ref = (data.get("reservationId") or "").strip()
            deadline = parse_deadline(data.get("buyLimitDate"), data.get("buyLimitTime"))
            if ref or deadline:
                credentials = session.credentials if session and ref else None
                self.payment.start_reminders(chat, ref, credentials, deadline)
            else:
                self.payment.start_reminders(chat)

        if status != "2":
            if session:
                session.reset()
                self.storage.save_user_session(session)
            self.storage.set_current_seat_index(chat, None)

        journey = None
        if status == "3" and running and running.search_params:
            p = running.search_params
            journey = (f"{p.src_locate}→{p.dst_locate} · {p.dep_date} "
                       f"{p.dep_time[:2]}:{p.dep_time[2:4]} 이후 · {p.passenger_count}명")
        rows = link_rows(journey)
        if status in ("0", "2"):
            if data.get("tripId"):
                try:
                    alerts = TripAlerts(self.storage, self.telegram)
                    trip = next((t for _, t in alerts.entries(chat) if t["id"] == data["tripId"]), None)
                    if trip:
                        rows = alerts.keyboard(trip)["inline_keyboard"]
                except Exception:
                    logger.warning("optional_trip_unavailable")
            rows = payment_rows(active_action(self.storage, chat)) + rows
        return {"inline_keyboard": rows}

    def deliver_next(self, chat):
        redis = self.storage.redis
        key = PREFIX + str(chat)
        with redis.lock(f"delivery-lock:{chat}", timeout=90, blocking_timeout=1):
            payload = redis.lindex(key, 0)
            if not payload:
                return
            if redis.exists(f"delivery-backoff:{chat}"):
                return
            try:
                data = json.loads(CryptoUtil.decrypt(payload))
            except (ValueError, TypeError):
                # Do not let an unreadable record block all future notifications.
                with redis.pipeline() as pipe:
                    pipe.setex("undelivered:" + secrets.token_hex(16), TTL, payload).lpop(key).execute()
                record_event(redis, "event_unreadable")
                return
            event_id = data["event"]
            receipt = "event-state:" + event_id
            with self.storage.reservation_lock(chat, timeout=60, blocking_timeout=2):
                saved = redis.get(receipt)
                if saved:
                    markup = json.loads(CryptoUtil.decrypt(saved))
                else:
                    running = self.storage.get_running_reservation(chat)
                    if not running or running.job_id != data["job"] or int(data["chatId"]) != chat:
                        redis.lpop(key)
                        record_event(redis, "stale_event")
                        return
                    markup = self.apply(data, running)
                    redis.setex(receipt, TTL, CryptoUtil.encrypt(json.dumps(markup)))
                if str(data["status"]) != "2":
                    current = self.storage.get_running_reservation(chat)
                    if current and current.job_id == data["job"]:
                        self.storage.delete_running_reservation(chat)
            attempts_key = "delivery-attempts:" + event_id
            if self.telegram.send_message(chat, data["msg"], reply_markup=markup) is False:
                attempts = redis.incr(attempts_key)
                redis.expire(attempts_key, TTL)
                record_event(redis, "notification_failed")
                if attempts < 6:
                    redis.setex(f"delivery-backoff:{chat}", 2 ** attempts, "1")
                    return
                redis.setex("undelivered:" + event_id, TTL, payload)
                record_event(redis, "notification_undelivered")
            else:
                record_event(redis, "notification_delivered")
            with redis.pipeline() as pipe:
                pipe.lpop(key).delete(receipt, attempts_key).execute()

    def run(self):
        next_cleanup = time.monotonic() + 60
        while True:
            try:
                if self.cleanup and time.monotonic() >= next_cleanup:
                    next_cleanup = time.monotonic() + 60
                    self.cleanup()
                for key in self.storage.redis.scan_iter(PREFIX + "*"):
                    try:
                        self.deliver_next(int(key.split(":")[-1]))
                    except Exception as error:
                        logger.warning("delivery_deferred error=%s", type(error).__name__)
            except Exception as error:
                logger.warning("event_scan_failed error=%s", type(error).__name__)
            time.sleep(2)

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="reservation-events").start()
