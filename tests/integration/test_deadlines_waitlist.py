"""Local Redis tests. All outbound messages and clocks are controlled."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from freezegun import freeze_time

from handlers.command_handler import CommandHandler
from models import PaymentStatus, ReservationPaymentStatus
from models.deadlines import now_kst, parse_deadline, reservation_deadline, seconds_left
from services.payment_reminder_service import PaymentReminderService
from services.multi_reservation_reminder_service import MultiReservationReminderService
from services.waitlist import Waitlist
from storage import RedisStorage
from telegramBot.telebotBackProcess import BackgroundReservationProcess


@pytest.fixture
def db(redis_container):
    storage = RedisStorage()
    assert redis_container or storage.redis.connection_pool.connection_kwargs["db"] == 15
    storage.redis.flushdb()
    yield storage
    storage.redis.flushdb()


@pytest.mark.parametrize("date,clock", [
    ("20260229", "120000"), ("20261231", "2400"), ("20261231", "120060"),
    ("20261231", "120"), (None, "1200"), ("20261001", None), ("20261231", "23:59"),
])
def test_invalid_deadline_is_never_guessed(date, clock):
    assert reservation_deadline(SimpleNamespace(buy_limit_date=date, buy_limit_time=clock)) is None


@freeze_time("2026-12-31 14:59:50")
def test_new_year_kst_and_precision():
    assert seconds_left(parse_deadline("20270101", "0000")) == 10
    assert seconds_left(parse_deadline("20270101", "000045")) == 55
    assert seconds_left(parse_deadline("20261231", "235900")) == 0


def test_actual_deadline_not_fixed_timeout(db):
    telegram = Mock()
    service = PaymentReminderService(db, telegram)
    service.interval_seconds = 30
    with freeze_time("2026-12-31 14:59:50") as clock:
        status = PaymentStatus(7, reminder_active=True, deadline=parse_deadline("20270101", "000025"))
        db.save_payment_status(status)
        assert db.get_payment_status(7).state == "PAYMENT_PENDING"
        with patch("services.payment_reminder_service.time.sleep", side_effect=clock.tick) as sleep:
            service._reminder_loop(7, status.reservation_time)
        assert [call.args[0] for call in sleep.call_args_list] == [30, 5]
        assert "5초" in telegram.send_message.call_args_list[0].args[1]
        assert db.get_payment_status(7).state == "CHECK_REQUIRED"
        assert not db.get_payment_status(7).reminder_active


def test_missing_deadline_and_restart(db):
    service = PaymentReminderService(db, Mock())
    with patch("services.payment_reminder_service.threading.Thread") as t:
        service.start_reminders(7, "R1")
        assert db.get_payment_status(7).state == "CHECK_REQUIRED"
        t.assert_not_called()
        deadline = now_kst() + timedelta(hours=3)
        service.start_reminders(8, "R2", Mock(), deadline)
        assert db.redis.ttl("payment_status:8") >= 14398
        assert t.call_args.kwargs["args"][2] is None
        t.reset_mock()
        PaymentReminderService(db, Mock()).restore_reminders()
        t.assert_called_once()
        assert t.call_args.kwargs["args"][2] is None
        service.confirm_payment(8)
        assert db.get_payment_status(8).state == "USER_CONFIRMED"
        assert PaymentStatus(8, completed=True, verification="PAID").state == "ISSUED"


def test_multi_seat_deadlines_and_paid_seat_not_expired(db):
    with freeze_time("2026-12-31 14:59:50") as clock:
        worker = SimpleNamespace(storage=db, chat_id=7, seat_strategy="random")
        for n, tm in enumerate(["0000", "000010", "030000", None]):
            seat = SimpleNamespace(rsv_id=str(n), buy_limit_date="20270101", buy_limit_time=tm)
            BackgroundReservationProcess._update_multi_reservation_status(worker, n, seat, 4)
        status = db.get_multi_reservation_status(7)
        assert db.redis.ttl("multi_reservation_status:7") >= 14400
        assert status.reservations[3].status is ReservationPaymentStatus.CHECK_REQUIRED
        assert status.get_most_urgent_reservation().seat_number == 1
        assert status.mark_reservation_paid(1)
        clock.tick(25)
        assert MultiReservationReminderService(db, Mock())._update_expired_reservations(status)
        status = db.get_multi_reservation_status(7)
        assert (status.get_expired_count(), status.get_paid_count(), status.get_pending_count()) == (1, 1, 1)
        assert not status.mark_reservation_paid(2)
        assert status.get_most_urgent_reservation().seat_number == 3


def test_waitlist_restart_and_transition(db):
    with freeze_time("2026-12-31 14:59:30") as clock:
        telegram = Mock()
        handler = CommandHandler(db, telegram, Mock(), Mock())
        assert handler.route_command(7, "/waitlist 20270101 0000 서울 부산")
        service = Waitlist(db, telegram)
        ident = service.summary(7).split()[0]
        assert "서울 부산" in service.summary(7)
        assert not service.summary(8)
        service.command(8, f"cancel {ident}")
        assert service.summary(7)
        telegram.reset_mock()
        service.tick()
        telegram.send_message.assert_not_called()
        clock.tick(30)
        Waitlist(db, telegram).tick()
        service.tick()
        telegram.send_message.assert_called_once()
        assert "배정 여부" in telegram.send_message.call_args.args[1]
        assert "5분" in service.command(7, f"assigned {ident} 20270101 0010")
        clock.tick(299)
        service.tick()
        assert telegram.send_message.call_count == 1
        clock.tick(1)
        service.tick()
        service.tick()
        assert telegram.send_message.call_count == 2
        assert "결제 기한" in telegram.send_message.call_args.args[1]
        assert "삭제" in service.command(7, f"cancel {ident}")
        assert not service.summary(7)


@freeze_time("2026-12-31 14:59:30")
def test_waitlist_rejects_invalid_or_past_times_and_cancels(db):
    telegram = Mock()
    service = Waitlist(db, telegram)
    for args in ["20261231 2359 서울", "20270230 1200 부산", "20270101 2400 서울", "20270101 0000"]:
        service.command(7, args)
        assert not service.summary(7)
    ident = service.command(7, "20270101 0000 서울").split()[0]
    service.command(7, f"assigned {ident} 20270101 0001")
    service.command(7, f"cancel {ident}")
    service.tick()
    telegram.send_message.assert_not_called()


def test_status_hides_completed_payment_and_shows_pending_only(db):
    telegram, reservation = Mock(), Mock()
    reservation.get_status.return_value = "여정 상태"
    handler = CommandHandler(db, telegram, reservation, Mock())
    db.save_payment_status(PaymentStatus(7, completed=True, reminder_active=False, verification="UNKNOWN"))
    handler.route_command(7, "/status")
    assert "최근 예약" not in telegram.send_message.call_args.args[1]

    db.save_payment_status(PaymentStatus(7, completed=False, reminder_active=True))
    handler.route_command(7, "/status")
    assert "결제 대기 중" in telegram.send_message.call_args.args[1]


@freeze_time("2026-12-31 14:59:30")
@pytest.mark.parametrize("clock,timeout", [("000000", 30), (None, None)])
def test_random_wait_uses_actual_deadline_and_never_advances_on_timeout(db, clock, timeout):
    worker = BackgroundReservationProcess.__new__(BackgroundReservationProcess)
    worker.storage, worker.chat_id, worker.passenger_count, worker.seat_strategy = db, 7, 2, "random"
    worker._send_callback = Mock()
    worker._reserve_single_seat_random = Mock(return_value=SimpleNamespace(
        rsv_id="0007", buy_limit_date="20270101", buy_limit_time=clock))
    with patch.object(db, "wait_for_payment", return_value=False) as wait:
        worker._run_random_reservation()
        if timeout:
            wait.assert_called_once_with(7, 0, timeout=timeout)
        else:
            wait.assert_not_called()
    worker._reserve_single_seat_random.assert_called_once()
    assert worker._send_callback.call_args.kwargs["status"] == 3
    assert db.get_current_seat_index(7) is None
