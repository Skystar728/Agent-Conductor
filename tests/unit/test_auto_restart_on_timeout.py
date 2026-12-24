"""Regression tests for payment verification without destructive timeout actions."""
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from models.deadlines import now_kst
from models import PaymentStatus, UserCredentials
from services.payment_reminder_service import PaymentReminderService, PaymentVerification
from utils.korail_compat import KorailClient
from utils.netfunnel import NetFunnelClient


@pytest.fixture
def reminder():
    from contextlib import nullcontext
    service = PaymentReminderService(Mock(), Mock(), Mock())
    service.storage.reservation_lock.return_value = nullcontext()
    service.storage.get_payment_status.return_value = PaymentStatus(
        chat_id=7, reminder_active=True, deadline=now_kst(), reservation_id="00123"
    )
    client = Mock()
    client.login.return_value = True
    client.issued_reservation_ids.return_value = set()
    client.reservations.return_value = []
    service._create_korail_client = Mock(return_value=client)
    return service, client


@pytest.mark.parametrize("issued,pending,expected", [
    ({"00123"}, [], PaymentVerification.PAID),
    ({"123"}, [], PaymentVerification.UNKNOWN),
    ({"other"}, ["00123"], PaymentVerification.UNPAID),
    (set(), ["other"], PaymentVerification.UNKNOWN),
    (set(), [], PaymentVerification.UNKNOWN),
])
def test_timeout_never_cancels_or_restarts(reminder, issued, pending, expected):
    service, client = reminder
    client.issued_reservation_ids.return_value = issued
    client.reservations.return_value = [SimpleNamespace(rsv_id=r) for r in pending]
    service._reminder_loop(7, credentials=UserCredentials("user", "pw"))
    status = service.storage.save_payment_status.call_args.args[0]
    assert status.verification == expected.value
    assert status.completed is (expected is PaymentVerification.PAID)
    assert not status.reminder_active
    service.reservation_service.restart_reservation.assert_not_called()
    client.cancel.assert_not_called()
    client.close.assert_called_once()
    service.telegram.send_message.assert_called_once()


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("HTTP 403"), ValueError("malformed")])
def test_failed_verification_has_no_followup_request(reminder, error):
    service, client = reminder
    client.issued_reservation_ids.side_effect = error
    service._reminder_loop(7, credentials=UserCredentials("user", "pw"))
    assert service.storage.save_payment_status.call_args.args[0].verification == "UNKNOWN"
    assert "확인하지 못했습니다" in service.telegram.send_message.call_args.args[1]
    client.reservations.assert_not_called()
    client.cancel.assert_not_called()
    service.reservation_service.restart_reservation.assert_not_called()


def test_no_reference_or_credentials_fails_closed(reminder):
    service, _ = reminder
    assert service._verify_korail_payment(None, UserCredentials("user", "pw")) is PaymentVerification.UNKNOWN
    assert service._verify_korail_payment("00123", None) is PaymentVerification.UNKNOWN
    service._create_korail_client.assert_not_called()


def test_stale_timer_cannot_finish_new_reservation(reminder):
    service, client = reminder
    service.storage.get_payment_status.side_effect = [
        PaymentStatus(7, reminder_active=True, deadline=now_kst(), reservation_id="00123"),
        PaymentStatus(7, reminder_active=True, deadline=now_kst(), reservation_id="OTHER"),
    ]
    client.issued_reservation_ids.return_value = {"00123"}
    service._reminder_loop(7, credentials=UserCredentials("user", "pw"))
    service.storage.save_payment_status.assert_not_called()
    service.telegram.send_message.assert_not_called()


def test_same_day_ticket_without_pnr_does_not_match():
    client = KorailClient("user", "pw", auto_login=False)
    data = {"strResult": "SUCC", "reservation_list": [{"ticket_list": [{"train_info": [
        {"h_run_dt": "20261223"}, {"h_run_dt": "20261223", "h_pnr_no": "00456"}
    ]}]}]}
    with patch.object(client._session, "post"), patch.object(client, "_parse_response_json", return_value=data):
        assert client.issued_reservation_ids() == {"00456"}
    client.close()


def test_queue_403_does_not_enter_protected_request():
    session = Mock()
    session.post.return_value.status_code = 403
    with pytest.raises(PermissionError):
        with NetFunnelClient(session).enter("search"):
            pytest.fail("request must not proceed")
    session.post.assert_called_once()


def test_verification_login_denied_stops_before_ticket_query(reminder):
    service, client = reminder
    client.login.side_effect = RuntimeError("HTTP 403")
    service._reminder_loop(7, credentials=UserCredentials("user", "pw"))
    assert service.storage.save_payment_status.call_args.args[0].verification == "UNKNOWN"
    client.issued_reservation_ids.assert_not_called()
    client.reservations.assert_not_called()
    client.close.assert_called_once()
    service.reservation_service.restart_reservation.assert_not_called()
