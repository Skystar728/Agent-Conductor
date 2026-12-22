from unittest.mock import Mock

from requests.exceptions import ConnectionError

from config.settings import settings
from services.korail_service import KorailService


class Http403Error(Exception):
    status_code = 403


class UnknownKorailError(RuntimeError):
    pass


class BlockedKorail:
    def __init__(self) -> None:
        self.logout_calls = 0

    def search_train(self, *_args, **_kwargs):
        raise Http403Error("code: -2000")

    def logout(self) -> None:
        self.logout_calls += 1


class UnknownErrorKorail:
    def search_train(self, *_args, **_kwargs):
        raise UnknownKorailError("새로운 코레일 오류")


class LogoutFailureKorail:
    def logout(self) -> None:
        raise ConnectionError("logout unavailable")


class Http429Error(Exception):
    status_code = 429


class CongestedThenHealthyKorail:
    def __init__(self) -> None:
        self.calls = 0

    def search_train(self, *_args, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            raise Http429Error("Too Many Requests")
        return []


def logged_in_service(korail_instance) -> KorailService:
    service = KorailService()
    service._korail_instance = korail_instance
    service._logged_in = True
    service._username = "test-user"
    service._password = "test-password"
    return service


def search(service: KorailService) -> list:
    return service.search_trains("20260920", "서울", "부산", verbose=False)


def test_normal_sleep_uses_configured_jitter(monkeypatch) -> None:
    service = KorailService()
    uniform = Mock(return_value=4.25)
    monkeypatch.setattr("services.korail_service.random.uniform", uniform)

    assert service.get_sleep_interval() == 4.25
    uniform.assert_called_once_with(
        settings.KORAIL_SEARCH_MIN_INTERVAL,
        settings.KORAIL_SEARCH_MAX_INTERVAL,
    )


def test_stepped_waf_circuit_breaker_rotates_session_and_logs_out(monkeypatch) -> None:
    korail = BlockedKorail()
    service = logged_in_service(korail)
    relogin_mock = Mock(return_value=True)
    monkeypatch.setattr(service, "_relogin", relogin_mock)

    # 1st WAF block -> 15 min cooldown (900s), session stays logged in
    assert search(service) == []
    assert service.get_sleep_interval() == settings.WAF_COOLDOWN_SCHEDULE[0]
    assert service.is_waf_max_exceeded() is False
    assert service.is_logged_in is True

    # 2nd WAF block -> rotates session via _relogin() before probe, escalates to 30 min (1800s)
    assert search(service) == []
    assert relogin_mock.call_count == 1
    assert service.get_sleep_interval() == settings.WAF_COOLDOWN_SCHEDULE[1]
    assert service.is_waf_max_exceeded() is False
    assert service.is_logged_in is True

    # 3rd WAF block (WAF_MAX_CONSECUTIVE_BLOCKS=3) -> logs out and clears local session
    assert search(service) == []
    assert relogin_mock.call_count == 2
    assert korail.logout_calls == 1
    assert service.is_waf_max_exceeded() is True
    assert service.is_logged_in is False
    assert service._korail_instance is None
    assert service._username is None
    assert service._password is None
    assert "-2000" in service.last_waf_error


def test_unknown_error_is_forwarded_to_llm_listener() -> None:
    service = logged_in_service(UnknownErrorKorail())
    listener = Mock()
    service.error_listener = listener

    assert search(service) == []
    listener.assert_called_once_with("UnknownKorailError: 새로운 코레일 오류")


def test_429_cooldown_returns_to_jitter_after_success(monkeypatch) -> None:
    service = logged_in_service(CongestedThenHealthyKorail())
    monkeypatch.setattr("services.korail_service.random.uniform", lambda *_args: 4.25)

    assert search(service) == []
    assert service.get_sleep_interval() == settings.RATE_LIMIT_COOLDOWN_SECONDS

    assert search(service) == []
    assert service.get_sleep_interval() == 4.25


def test_logout_clears_local_session_when_remote_logout_fails() -> None:
    service = logged_in_service(LogoutFailureKorail())

    service.logout()

    assert service.is_logged_in is False
    assert service._korail_instance is None
    assert service._username is None
    assert service._password is None


class MaintenanceKorail:
    def __init__(self) -> None:
        self.maintenance = True

    def search_train(self, *_args, **_kwargs):
        if self.maintenance:
            raise RuntimeError("보다 편리한 서비스를 제공하기 위해 서비스를 일시중지하오니 양해해 주시기 바랍니다. (S000)")
        return ["KTX 101"]

    def login(self) -> bool:
        return not self.maintenance


def test_maintenance_error_enters_standby_and_recovers(monkeypatch) -> None:
    korail = MaintenanceKorail()
    service = logged_in_service(korail)
    listener = Mock()
    service.maintenance_listener = listener

    monkeypatch.setattr("services.korail_service.random.uniform", lambda a, b: 240.0)

    # 1. First search encounters maintenance error
    assert search(service) == []
    assert service.is_in_maintenance() is True
    assert service.get_sleep_interval() == 240.0
    listener.assert_called_once()
    assert listener.call_args[0][0] is True  # is_active = True
    assert "S000" in listener.call_args[0][1] or "일시중지" in listener.call_args[0][1]

    # 2. While in maintenance and login fails, it remains in standby
    service._logged_in = False
    monkeypatch.setattr(service, "_relogin", Mock(return_value=False))
    assert search(service) == []
    assert service.is_in_maintenance() is True
    assert service.get_sleep_interval() == 240.0

    # 3. Server finishes maintenance - relogin succeeds and search resumes
    korail.maintenance = False
    monkeypatch.setattr(service, "_relogin", Mock(side_effect=lambda: setattr(service, '_logged_in', True) or True))
    monkeypatch.setattr("services.korail_service.random.uniform", lambda a, b: 4.25)

    trains = search(service)
    assert trains == ["KTX 101"]
    assert service.is_in_maintenance() is False
    assert service.get_sleep_interval() == 4.25


def test_new_korail_waf_version_rate_limit_and_maintenance_codes() -> None:
    service = KorailService()

    # DynaPath / version gate codes should trigger WAF block detection
    for msg in [
        "최신 버전으로 업데이트해 주세요 (-8204)",
        "네트워크 정책 차단 (-8202)",
        "클라이언트 검증 실패 (-8004)",
        "토큰 형식 오류 (-4001)",
        "macro_err1",
        "최신버전으로 업데이트하신 후 이용하여 주십시오. (SUPDATE)",
    ]:
        assert service._is_waf_block_error(RuntimeError(msg), msg) is True

    # Korail rate limit codes
    for msg in ["요청 제한 (BT019)", "요청 제한 (BT023)"]:
        assert service._is_rate_limit_error(RuntimeError(msg), msg) is True

    # Korail emergency maintenance code
    assert service._is_maintenance_error(RuntimeError("비상 점검 (SEMGTK)"), "비상 점검 (SEMGTK)") is True


def test_micro_break_pauses_at_configured_attempt_interval(monkeypatch) -> None:
    service = KorailService()
    sleep_mock = Mock()
    monkeypatch.setattr("services.korail_service.time.sleep", sleep_mock)
    monkeypatch.setattr("services.korail_service.random.uniform", lambda _a, _b: 75.0)

    assert service._maybe_take_micro_break(199) is False
    sleep_mock.assert_not_called()

    assert service._maybe_take_micro_break(settings.MICRO_BREAK_EVERY_ATTEMPTS) is True
    sleep_mock.assert_called_once_with(75.0)


def test_cancel_reservations_invokes_korail_cancel() -> None:
    korail = Mock()
    service = logged_in_service(korail)
    rsv1, rsv2 = Mock(rsv_id="R1"), Mock(rsv_id="R2")

    service._cancel_reservations([rsv1, rsv2])

    assert korail.cancel.call_count == 2
    korail.cancel.assert_any_call(rsv1)
    korail.cancel.assert_any_call(rsv2)


def test_extract_departure_time_prefers_dep_time_attribute() -> None:
    service = KorailService()
    train = Mock(dep_time="094400")
    assert service._extract_departure_time(train) == 944

    # Fallback to string parsing when dep_time is absent
    assert service._extract_departure_time("[KTX] 12월 26일, 울산(통도사)~서울(15:50~17:57)") == 1550


def test_past_departure_window_stops_loop_immediately() -> None:
    korail = Mock()
    service = logged_in_service(korail)

    result = service.search_and_reserve_loop(
        dep_date="20200101",
        src_locate="서울",
        dst_locate="부산",
        dep_time="090000",
        max_dep_time="1200",
    )

    assert result is None
    assert service.is_departure_expired() is True
    korail.search_train.assert_not_called()


def test_adaptive_pacing_scales_with_departure_proximity() -> None:
    from datetime import datetime, timedelta, timezone

    kst = timezone(timedelta(hours=9))
    now = datetime.now(kst)
    service = KorailService()

    # > 48h ahead -> relaxed 15~25s
    far = now + timedelta(hours=72)
    service._target_dep_date = far.strftime("%Y%m%d")
    service._target_dep_time = far.strftime("%H%M00")
    assert service._get_adaptive_interval_bounds() == (15.0, 25.0)

    # 12h ~ 48h ahead -> moderate 6~10s
    mid = now + timedelta(hours=24)
    service._target_dep_date = mid.strftime("%Y%m%d")
    service._target_dep_time = mid.strftime("%H%M00")
    assert service._get_adaptive_interval_bounds() == (6.0, 10.0)

    # <= 12h ahead -> fast base interval
    near = now + timedelta(hours=3)
    service._target_dep_date = near.strftime("%Y%m%d")
    service._target_dep_time = near.strftime("%H%M00")
    assert service._get_adaptive_interval_bounds() == (
        settings.TRAIN_SEARCH_MIN_INTERVAL,
        settings.TRAIN_SEARCH_MAX_INTERVAL,
    )


