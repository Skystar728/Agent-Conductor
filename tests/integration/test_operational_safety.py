"""Run with an isolated Redis. All network senders and reservation processes are doubles."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock, patch

import pytest
from flask import Flask
from flask_restful import Api

from api.telegram_webhook import TelegramWebhook
from api.webhook_guard import protect_webhook
from models import (PaymentStatus, RunningReservation, TrainSearchParams, UserCredentials, UserSession,
                    MultiReservationStatus, SingleReservationInfo, ReservationPaymentStatus)
from models.deadlines import now_kst
from services.payment_actions import active_action
from services.payment_reminder_service import PaymentReminderService
from services.reservation_events import ReservationEvents, enqueue
from services.reservation_service import ReservationService
from storage.redis import RedisStorage
from utils.crypto import CryptoUtil
from utils.netfunnel import NetFunnelClient, QueueAdmissionError

SECRET = "s" * 40
HEADER = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
CHAT = 73481
PARAMS = TrainSearchParams("20991231", "서울", "부산", "080000")


@pytest.fixture
def db():
    storage = RedisStorage()
    storage.redis.flushdb()
    yield storage
    storage.redis.flushdb()


@pytest.fixture
def harness(db):
    app = Flask(__name__)
    bot = Mock()
    payment = PaymentReminderService(db, bot)
    reservation = Mock()
    reservation.get_status.return_value = "status"
    protect_webhook(app, db, SECRET)
    Api(app).add_resource(TelegramWebhook, "/telebot", resource_class_kwargs={
        "storage": db, "telegram_service": bot, "reservation_service": reservation,
        "payment_reminder_service": payment,
    })
    return app.test_client(), bot


def click(client, action, number):
    return client.post("/telebot", headers=HEADER, json={
        "update_id": number, "callback_query": {"id": str(number), "data": action,
                                               "message": {"chat": {"id": CHAT}}},
    })


def test_guard_blocks_forgery_and_replay(harness):
    client, bot = harness
    data = {"update_id": 42, "message": {"chat": {"id": CHAT}, "text": "/help"}}
    assert client.post("/telebot", json=data).status_code == 403
    assert client.post("/telebot", json=data, headers={next(iter(HEADER)): "wrong"}).status_code == 403
    assert client.post("/telebot", json={}, headers=HEADER).status_code == 400
    assert client.get("/telebot").status_code == 405
    bot.send_message.assert_not_called()
    for _ in range(2):
        assert client.post("/telebot", json=data, headers=HEADER).status_code == 200
    bot.send_message.assert_called_once()


def test_guard_requires_secret():
    with pytest.raises(ValueError):
        protect_webhook(Flask(__name__), Mock(), "")


def test_admin_input_not_logged(harness, db, caplog):
    client, bot = harness
    db.set_waiting_for_admin_password(CHAT, True)
    with caplog.at_level("DEBUG"):
        client.post("/telebot", headers=HEADER, json={"update_id": 84, "message": {
            "message_id": 12, "chat": {"id": CHAT}, "text": "private-admin-test-secret"}})
    bot.delete_message.assert_called_once_with(CHAT, 12)
    assert "private-admin-test-secret" not in caplog.text
    assert not db.is_waiting_for_admin_password(CHAT)


def test_old_button_does_not_confirm_new_payment(harness, db):
    client, bot = harness
    db.save_payment_status(PaymentStatus(CHAT, reservation_id="first", reminder_active=True))
    old = active_action(db, CHAT)
    db.save_payment_status(PaymentStatus(CHAT, reservation_id="second", reminder_active=True))
    new = active_action(db, CHAT)
    assert new != old and len(new) <= 64 and "second" not in new
    for i, value in enumerate((old, "PAYMENT_CONFIRMED")):
        click(client, value, i)
        assert db.get_payment_status(CHAT).reminder_active
    click(client, new, 3)
    assert db.get_payment_status(CHAT).issuance == "CHECK_REQUIRED"
    click(client, new, 4)
    assert "만료" in bot.send_message.call_args.args[1]


def test_seat_button_cannot_advance_next_seat(harness, db):
    client, _ = harness
    now = now_kst()
    seats = [SingleReservationInfo(str(i), None, now, now + timedelta(minutes=5),
                                    ReservationPaymentStatus.PENDING, i, "test") for i in (1, 2)]
    db.save_multi_reservation_status(MultiReservationStatus(CHAT, seats, 2, "random", now))
    db.set_current_seat_index(CHAT, 0)
    first = active_action(db, CHAT)
    click(client, first, 1)
    assert db.is_payment_ready(CHAT, 0)
    db.set_current_seat_index(CHAT, 1)
    click(client, first, 2)
    assert not db.is_payment_ready(CHAT, 1)
    assert db.get_current_seat_index(CHAT) == 1
    click(client, active_action(db, CHAT), 3)
    assert db.is_payment_ready(CHAT, 1)


def test_concurrent_start_has_one_owner(db):
    barrier = Barrier(2)
    service = ReservationService(db, Mock())

    def start():
        barrier.wait(timeout=3)
        return service.start_reservation_process(CHAT, "member", "secret", PARAMS)

    with patch("subprocess.Popen") as popen, ThreadPoolExecutor(2) as pool:
        popen.return_value.pid = 321
        results = list(pool.map(lambda _: start(), range(2)))
        assert sorted(results) == [False, True]
        popen.assert_called_once()
        assert "member" not in popen.call_args.args[0] and "secret" not in popen.call_args.args[0]
        assert db.get_running_reservation(CHAT).job_id == popen.call_args.kwargs["env"]["RESERVATION_JOB_ID"]


def test_failed_launch_releases_lock(db):
    service = ReservationService(db, Mock())
    with patch("subprocess.Popen", side_effect=OSError):
        assert not service.start_reservation_process(CHAT, "member", "secret", PARAMS)
    assert not db.redis.exists(f"reservation-lock:{CHAT}")
    assert db.get_running_reservation(CHAT) is None


def test_restart_recovery_preserves_pending_events_and_clears_stale_credentials(db):
    db.save_user_session(UserSession(CHAT, credentials=UserCredentials("user", "sensitive")))
    key = f"user_session:{CHAT}"
    assert "sensitive" not in db.redis.get(key)
    assert 0 < db.redis.ttl(key) <= 3600
    db.save_running_reservation(RunningReservation(CHAT, 98765, search_params=PARAMS, job_id="current"))
    service = ReservationService(db, Mock())
    with patch("os.kill", side_effect=ProcessLookupError):
        enqueue(db, "current", {"chatId": CHAT, "msg": "result", "status": 3})
        assert service.cleanup_stale_reservations() == 0
        db.redis.delete(f"reservation-events:{CHAT}")
        assert service.cleanup_stale_reservations() == 1
        assert db.get_user_session(CHAT).credentials is None
        assert db.get_running_reservation(CHAT) is None


def test_event_recovery_retries_delivery_only(db):
    bot, payment = Mock(), Mock()
    events = ReservationEvents(db, bot, payment, Mock())
    db.save_running_reservation(RunningReservation(CHAT, 123, search_params=PARAMS, job_id="new"))
    payload = {"chatId": CHAT, "status": 0, "msg": "sensitive-result"}
    enqueue(db, "old", payload)
    events.deliver_next(CHAT)
    bot.send_message.assert_not_called()
    assert db.get_running_reservation(CHAT).job_id == "new"
    enqueue(db, "new", payload)
    key = f"reservation-events:{CHAT}"
    assert "sensitive-result" not in db.redis.lindex(key, 0)
    bot.send_message.side_effect = [False, True]
    events.deliver_next(CHAT)
    assert db.get_running_reservation(CHAT) is None
    assert db.redis.llen(key) == 1
    db.redis.delete(f"delivery-backoff:{CHAT}")
    ReservationEvents(db, bot, payment, Mock()).deliver_next(CHAT)
    payment.start_reminders.assert_called_once_with(CHAT)
    assert not db.redis.exists(key)


def test_encryption_failure_never_persists_password(db):
    with patch.object(CryptoUtil, "_get_fernet", side_effect=ValueError):
        with pytest.raises(ValueError):
            db.save_user_session(UserSession(CHAT, credentials=UserCredentials("user", "private")))
    assert db.get_user_session(CHAT) is None


@pytest.mark.parametrize("body", ["", "5101:200:", "5101:500:key=ignored", "5101:202:ttl=1"])
def test_unconfirmed_queue_never_enters(body):
    session = Mock()
    session.post.return_value = Mock(status_code=200, text=body)
    with pytest.raises(QueueAdmissionError), NetFunnelClient(session).enter("search"):
        pytest.fail("Should not enter without an explicit grant")


def test_expired_queue_never_enters():
    session = Mock()
    with pytest.raises(QueueAdmissionError), NetFunnelClient(session, wait_limit=0).enter("search"):
        pytest.fail("Expired queue")
    session.post.assert_not_called()


def test_status_uses_the_same_confirmation_token(harness, db):
    client, bot = harness
    db.save_payment_status(PaymentStatus(CHAT, reservation_id="status", reminder_active=True))
    client.post("/telebot", headers=HEADER, json={"update_id": 5, "message": {
        "chat": {"id": CHAT}, "text": "/status"}})
    buttons = bot.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
    assert active_action(db, CHAT) in {b.get("callback_data") for row in buttons for b in row}


def test_reused_pid_is_not_signalled(db):
    db.save_running_reservation(RunningReservation(CHAT, 777, search_params=PARAMS, job_id="lost"))
    with patch("services.reservation_jobs.Path.read_bytes", return_value=b"RESERVATION_JOB_ID=other"), patch("os.kill") as kill:
        assert ReservationService(db, Mock()).cancel_reservation(CHAT)
        kill.assert_not_called()


def test_failed_notifications_are_bounded_and_encrypted(db):
    bot = Mock()
    bot.send_message.return_value = False
    events = ReservationEvents(db, bot, Mock(), Mock())
    db.save_running_reservation(RunningReservation(CHAT, 123, search_params=PARAMS, job_id="current"))
    enqueue(db, "current", {"chatId": CHAT, "status": 3, "msg": "private-notification"})
    for _ in range(7):
        db.redis.delete(f"delivery-backoff:{CHAT}")
        events.deliver_next(CHAT)
    assert bot.send_message.call_count == 6
    failed, = db.redis.scan_iter("undelivered:*")
    assert "private-notification" not in db.redis.get(failed)
    assert 0 < db.redis.ttl(failed) <= 86400
    assert not db.redis.exists(f"reservation-events:{CHAT}")


def test_app_routes_are_protected(db):
    import runpy
    from pathlib import Path
    from config.settings import settings
    from services.telegram_service import TelegramService

    with patch.object(settings, "TELEGRAM_WEBHOOK_SECRET", SECRET), patch.object(TelegramService, "setup_bot_commands"):
        app = runpy.run_path(str(Path(__file__).parents[2] / "src/app.py"))["application"]
        client = app.test_client()
        assert client.get("/check_payment").status_code == 404
        assert client.get("/telebot").status_code == 405
        assert client.post("/telebot", json={"update_id": 7}).status_code == 403
        assert client.post("/telebot", headers=HEADER, json={"update_id": 7}).status_code == 200
        assert client.get("/static/korail.html").status_code == 200


def test_edit_removes_only_clicked_button():
    from services.telegram_service import TelegramService
    bot = TelegramService("fake-token")
    bot.session = Mock()
    link = {"text": "열기", "url": "https://example.org"}
    message = {"message_id": 5, "reply_markup": {"inline_keyboard": [
        [{"text": "결제완료", "callback_data": "pay:test"}], [link]
    ]}}
    bot.remove_payment_button(CHAT, message, "pay:test")
    assert bot.session.post.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"] == [[link]]


def test_webhook_unavailable_redis_never_dispatches(harness, db):
    from redis.exceptions import ConnectionError
    client, bot = harness
    with patch.object(db.redis, "set", side_effect=ConnectionError):
        response = click(client, "pay:invalid", 9)
        assert response.status_code == 503
        bot.answer_callback_query.assert_not_called()
