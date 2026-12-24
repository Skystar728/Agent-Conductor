"""Trip alert timing and Telegram handoff, using isolated Redis and a mock bot."""
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask
from flask_restful import Api
from freezegun import freeze_time
import pytest

from api import TelegramWebhook
from services.trip_alerts import TripAlerts, events, link_rows, schedule, trip_text
from storage import RedisStorage
from telegramBot.telebotBackProcess import BackgroundReservationProcess


@pytest.fixture
def alerts(redis_container, monkeypatch):
    monkeypatch.delenv("KORAIL_APP_BRIDGE_URL", raising=False)
    monkeypatch.setenv("NGROK_DOMAIN", "https://rail.example.org/")
    storage = RedisStorage()
    assert redis_container or storage.redis.connection_pool.connection_kwargs["db"] == 15
    storage.redis.flushdb()
    service = TripAlerts(storage, Mock())
    service.storage = storage
    yield service
    storage.redis.flushdb()


def test_links_only_use_https_and_copy_text(alerts):
    rows = link_rows("서울→부산")
    assert rows[0][0]["url"] == "https://rail.example.org/static/korail.html"
    assert all(b["url"].startswith("https://") for row in rows for b in row if "url" in b)
    assert rows[-1][0]["copy_text"]["text"] == "서울→부산"
    folder = Path(__file__).resolve().parents[2] / "src/static"
    app = Flask(__name__, static_folder=str(folder))
    response = app.test_client().get("/static/korail.html?redirect=untrusted")
    assert response.status_code == 200
    for target in ("korailtalk://navigation?view=ticket", "korailtalk://navigation?view=booking",
                   "https://apps.apple.com", "https://play.google.com", "https://www.korail.com/"):
        assert target in response.text
    assert "untrusted" not in response.text


@pytest.mark.parametrize("host", ["", "http://rail.example.org", "a.com@evil.com", "rail.com/other"])
def test_bad_origin_keeps_official_fallback(monkeypatch, host):
    monkeypatch.delenv("KORAIL_APP_BRIDGE_URL", raising=False)
    monkeypatch.setenv("NGROK_DOMAIN", host)
    assert link_rows()[0][0]["url"] == "https://www.korail.com/ticket/search/general"


def test_custom_bridge_url_overrides_ngrok(monkeypatch):
    monkeypatch.setenv("NGROK_DOMAIN", "rail.example.org")
    monkeypatch.setenv("KORAIL_APP_BRIDGE_URL", "https://skystar728.github.io/Agent-Conductor/korail.html")
    assert link_rows()[0][0]["url"] == "https://skystar728.github.io/Agent-Conductor/korail.html"

    monkeypatch.setenv("KORAIL_APP_BRIDGE_URL", "http://insecure.example.com/korail.html")
    assert link_rows()[0][0]["url"] == "https://rail.example.org/static/korail.html"


@freeze_time("2026-12-25 00:00:00")
def test_six_due_times_restart_and_no_duplicate(alerts):
    item = alerts.save(7, schedule("20261227", "1830", "2107", "서울→부산"), "all")
    due = list(events(item))
    assert [datetime.utcfromtimestamp(t).strftime("%d %H:%M") for t, _ in due] == [
        "26 11:00", "27 08:30", "27 09:00", "27 09:20", "27 11:52", "27 12:02"]
    for n, (at, title) in enumerate(due, 1):
        with freeze_time(datetime.utcfromtimestamp(at)):
            alerts.tick()
            TripAlerts(alerts.storage, alerts.telegram).tick()
            assert alerts.telegram.send_message.call_count == n
            assert title in alerts.telegram.send_message.call_args.args[1]
            assert alerts.telegram.send_message.call_args.args[0] == 7


def test_midnight_and_short_hops():
    item = schedule("20261231", "2357", "0005", "야간")
    assert "01/01 00:05" in trip_text(item)
    assert [label for _, label in events(dict(item, mode="arr"))] == ["도착 5분 전"]
    assert schedule("20260229", "0900", "1000", "잘못된 날짜") is None
    assert schedule("20260101", "2400", "1000", "시간") is None
    assert schedule("20260101", "0900", "0900", "시간") is None


@freeze_time("2026-12-27 09:00:00")
def test_edit_delete_isolation_and_late_registration(alerts):
    alerts.command(7, "20261227 1830 2107 서울 부산")
    key, item = next(alerts.entries(7))
    ident = item["id"]
    alerts.command(8, "cancel " + ident)
    assert alerts.db.exists(key)
    alerts.command(7, "arr " + ident)
    assert next(alerts.entries(7))[1]["mode"] == "arr"
    assert alerts.db.ttl(key) > 0
    alerts.command(7, "off " + ident)
    alerts.telegram.reset_mock()
    with freeze_time("2026-12-27 09:20:00"):
        alerts.tick()
        alerts.telegram.send_message.assert_not_called()
    alerts.command(7, "cancel " + ident)
    assert not alerts.summary(7)


@freeze_time("2026-12-27 09:00:25")
def test_no_backfill_after_due_minute_or_late_opt_in(alerts):
    alerts.save(7, schedule("20261227", "1830", "2107", "서울 부산"), "all")
    alerts.tick()
    with freeze_time("2026-12-27 09:22:00"):
        alerts.tick()
    alerts.telegram.send_message.assert_not_called()


@freeze_time("2026-12-26 01:00:00")
def test_worker_to_telegram_opt_in(alerts):
    app = Flask(__name__)
    Api(app).add_resource(TelegramWebhook, "/telebot", resource_class_kwargs={
        "storage": alerts.storage, "telegram_service": alerts.telegram,
        "reservation_service": Mock(), "payment_reminder_service": Mock(),
    })
    worker = BackgroundReservationProcess.__new__(BackgroundReservationProcess)
    worker.storage, worker.telegram, worker.chat_id = alerts.storage, alerts.telegram, "7"
    worker.src_locate, worker.dst_locate, worker.dep_date = "서울", "부산", "20261227"
    res = SimpleNamespace(dep_time="183000", arr_time="210700", train_no="123", train_type_name="KTX")
    from services.reservation_events import ReservationEvents
    from models import RunningReservation, TrainSearchParams
    from utils.crypto import CryptoUtil
    import json
    alerts.storage.save_running_reservation(RunningReservation(
        7, 123, job_id="test-job", search_params=TrainSearchParams("20261227", "서울", "부산", "180000")))
    with patch.dict("os.environ", {"RESERVATION_JOB_ID": "test-job"}):
        worker._send_callback("예약", status=0, trip_reservation=res)
    params = json.loads(CryptoUtil.decrypt(alerts.storage.redis.lindex("reservation-events:7", 0)))
    client = app.test_client()
    ReservationEvents(alerts.storage, alerts.telegram, Mock(), Mock()).deliver_next(7)
    rows = alerts.telegram.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"]
    assert "서울→부산 KTX 123" in rows[-2][0]["copy_text"]["text"]
    ident = params["tripId"]
    assert next(alerts.entries(7))[1]["mode"] == "off"
    for data in (rows[-1][0]["callback_data"], "/trip all " + ident):
        client.post("/telebot", json={"callback_query": {
            "id": "test", "data": data, "message": {"chat": {"id": 7}}}})
    assert next(alerts.entries(7))[1]["mode"] == "all"
    assert alerts.telegram.answer_callback_query.call_count == 2
    client.post("/telebot", json={"message": {"chat": {"id": 7}, "text": "/korail"}})
    assert alerts.telegram.send_message.call_args.kwargs["reply_markup"]["inline_keyboard"] == link_rows()


def test_rejected_button_keeps_message():
    from services.telegram_service import TelegramService
    bot = TelegramService("dummy")
    bot.session.post = Mock(side_effect=[Mock(status_code=400, text="BUTTON_URL_INVALID"), Mock(status_code=200)])
    assert bot.send_message(7, "예약", reply_markup={"inline_keyboard": link_rows("서울 부산")})
    assert bot.session.post.call_args.kwargs["json"] == {"chat_id": 7, "text": "예약"}


@freeze_time("2026-12-26 01:00:00")
def test_duplicate_reservations_preserve_alert_preferences(alerts):
    trip = schedule("20261227", "1830", "2107", "서울 부산")
    item = alerts.save(7, trip, "off")
    alerts.command(7, "20261227 1830 2107 서울 부산")
    assert alerts.save(7, trip, "off")["mode"] == "all"
    assert len(list(alerts.entries(7))) == 1
    assert alerts.db.ttl("trip:7:" + item["id"]) > 0


@freeze_time("2026-12-27 09:19:59")
def test_retry_only_within_notification_window(alerts):
    alerts.save(7, schedule("20261227", "1830", "2107", "열차"), "dep")
    alerts.telegram.send_message.side_effect = [False, True]
    with freeze_time("2026-12-27 09:20:01"):
        alerts.tick()
        alerts.tick()
        assert alerts.telegram.send_message.call_count == 1
        marker = next(alerts.db.scan_iter(match="trip_sent:7:*"))
        assert 0 < alerts.db.ttl(marker) <= 10
        alerts.db.delete(marker)
        alerts.tick()
        assert alerts.telegram.send_message.call_count == 2
