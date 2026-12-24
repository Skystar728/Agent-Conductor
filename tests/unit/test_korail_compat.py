"""Unit tests for Korail+ 7.1.5 client and DynaPath v2 token generation."""

import hashlib
import json
import struct
from unittest.mock import MagicMock, patch

import pytest

from korail2 import KorailError, ReserveOption, TrainType
from utils.korail_compat import (
    DynaPathV2Engine,
    KORAIL_LOGOUT,
    KORAIL_MYRESERVATIONLIST,
    KORAIL_MYTICKETLIST,
    KORAIL_SEARCH_SCHEDULE,
    KORAIL_TICKETRESERVATION,
    KorailClient,
    KorailClient708,
)


def _decode_v2_token(token: str) -> bytes:
    """Independent reverse decoder to verify DynaPath v2 wire format, MAC, and plaintext."""
    assert token.startswith("201")
    body = token[3:]
    alphabet = DynaPathV2Engine._ALPHABET
    idx_map = {ch: i for i, ch in enumerate(alphabet)}
    width_to_bytes = {2: 1, 3: 2, 5: 3, 6: 4}

    raw = bytearray()
    pos = 0
    while pos < len(body):
        rem = len(body) - pos
        width = 6 if rem >= 6 else rem
        nbytes = width_to_bytes[width]
        chunk = body[pos : pos + width]
        val = 0
        for ch in chunk:
            val = val * 62 + idx_map[ch]
        raw.extend(val.to_bytes(nbytes, "big"))
        pos += width

    nonce_le = bytes(raw[:4])
    mac3 = bytes(raw[4:7])
    encrypted = bytes(raw[7:])

    expected_mac3 = hashlib.sha256(DynaPathV2Engine._SECRET + nonce_le + encrypted).digest()[:3]
    assert mac3 == expected_mac3

    plaintext = bytearray()
    for offset in range(0, len(encrypted), 32):
        block_idx = struct.pack(">I", offset // 32)
        mask = hashlib.sha256(DynaPathV2Engine._SECRET + nonce_le + block_idx).digest()
        chunk = encrypted[offset : offset + 32]
        plaintext.extend(b ^ mask[i] for i, b in enumerate(chunk))
    return bytes(plaintext)


class TestDynaPathV2Engine:
    def test_data_endpoint_uses_full_envelope_and_valid_mac(self):
        engine = DynaPathV2Engine()
        token = engine.generate_token(
            device_id="0123456789abcdef",
            ts=1766365200000,
            nonce=0x12345678,
        )
        assert token.startswith("201")
        plaintext = _decode_v2_token(token).decode("ascii")
        assert plaintext.startswith("!v=2&es=533034890897565508&ts=1766365200000&st=Android&sv=2.0.3&ai=korailplus&")
        assert "&os=" in plaintext
        assert "&dm=" in plaintext
        assert "&iid=" in plaintext
        # The real app sends full attestation fields on every declaration, not only login
        assert "&mf=" in plaintext
        assert "&kl=990094375841594426" in plaintext
        assert "&ec=" not in plaintext

    def test_login_endpoint_uses_login_envelope(self):
        engine = DynaPathV2Engine()
        token = engine.generate_token(
            device_id="0123456789abcdef",
            ts=1766365200000,
            nonce=0x00ABCDEF,
        )
        plaintext = _decode_v2_token(token).decode("ascii")
        assert "es=533034890897565508" in plaintext
        assert "&mf=" in plaintext
        assert "&bd=" in plaintext
        assert "&sl=34" in plaintext
        assert "&sb=0" in plaintext
        assert "&kl=990094375841594426" in plaintext
        assert "&ec=" not in plaintext

    def test_op_id_state_machine_transitions(self):
        engine = DynaPathV2Engine()
        engine.note_result(False)
        rejected = _decode_v2_token(engine.generate_token("0123456789abcdef", ts=1766365200000, nonce=1)).decode("ascii")
        assert "es=674926635053674478" in rejected
        engine.note_result(True)
        accepted = _decode_v2_token(engine.generate_token("0123456789abcdef", ts=1766365200000, nonce=2)).decode("ascii")
        assert "es=533034890897565508" in accepted


class TestKorailClientProtocol:
    def test_backward_compatible_alias(self):
        assert KorailClient708 is KorailClient

    def test_search_train_posts_form_data_with_7_1_5_and_v2_token(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = json.dumps({"strResult": "FAIL", "h_msg_cd": "P100", "h_msg_txt": "No results"})

        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            with pytest.raises(Exception):
                client.search_train("서울", "부산", "20261228", "090000", train_type=TrainType.KTX)

            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            assert args[0] == KORAIL_SEARCH_SCHEDULE
            assert "data" in kwargs
            assert "params" not in kwargs
            assert kwargs["data"]["Version"] == "440973187"
            assert kwargs["data"]["AppVersion"] == "7.1.5"
            assert kwargs["headers"]["x-dynapath-m-token"].startswith("201")

    def test_reserve_uses_post_form_data_with_7_1_5_and_v2_token(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)
        mock_train = MagicMock()
        mock_train.has_seat.return_value = True
        mock_train.has_general_seat.return_value = True
        mock_train.dep_date = "20261228"
        mock_train.dep_code = "0001"
        mock_train.dep_time = "090000"
        mock_train.arr_code = "0020"
        mock_train.train_no = "001"
        mock_train.run_date = "20261228"
        mock_train.train_type = "00"
        mock_train.train_group = "100"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = json.dumps({"strResult": "FAIL", "h_msg_cd": "ERR211161", "h_msg_txt": "Sold out"})

        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            with pytest.raises(Exception):
                client.reserve(mock_train, option=ReserveOption.GENERAL_FIRST)

            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            assert args[0] == KORAIL_TICKETRESERVATION
            assert "data" in kwargs
            assert kwargs["data"]["Version"] == "440973187"
            assert kwargs["data"]["AppVersion"] == "7.1.5"
            assert kwargs["headers"]["x-dynapath-m-token"].startswith("201")

    def test_parse_response_json_raises_korail_error_with_status_on_403_waf(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = json.dumps({"code": -2000, "message": "매크로 등 미허가 도구 사용 시 이용이 제한될 수 있습니다."})

        with pytest.raises(KorailError) as exc_info:
            client._parse_response_json(mock_resp)

        assert getattr(exc_info.value, "status_code", None) == 403
        assert "-2000" in str(exc_info.value)
        assert client._engine._current_op_id == client._engine.RETRY_OP_ID

    def test_cancel_posts_form_body_with_timeout_and_app_version(self):
        client = KorailClient("user@example.com", "pw", auto_login=False)
        rsv = MagicMock()
        rsv.rsv_id = "320261203502109"
        rsv.journey_no = "001"
        rsv.journey_cnt = "01"
        rsv.rsv_chg_no = "00000"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = json.dumps({"strResult": "SUCC", "h_msg_cd": "IRZ000001", "h_msg_txt": "OK"})

        with patch.object(client._session, "post", return_value=mock_resp) as mock_post:
            assert client.cancel(rsv) is True
            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["data"]["txtPnrNo"] == "320261203502109"
            assert kwargs["data"]["AppVersion"] == "7.1.5"
            assert kwargs["timeout"] == KorailClient.REQUEST_TIMEOUT

    def test_close_releases_http_session(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)
        with patch.object(client._session, "close") as mock_close:
            client.close()
            mock_close.assert_called_once()

    def test_logout_posts_to_login_logout_endpoint(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)
        client.logined = True
        with patch.object(client._session, "post") as mock_post:
            client.logout()
            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            assert args[0] == KORAIL_LOGOUT
            assert args[0].endswith("/classes/com.korail.mobile.login.Logout")
            assert kwargs["data"]["AppVersion"] == "7.1.5"
            assert client.logined is False

    def test_issued_reservation_ids_and_reservations_use_post_form_data(self):
        client = KorailClient("user@example.com", "pw", auto_login=False, enable_netfunnel=False)

        ticket_resp = MagicMock(
            status_code=200,
            text=json.dumps({
                "strResult": "SUCC",
                "reservation_list": [{"ticket_list": [{"train_info": [{"h_pnr_no": "320261203502109"}]}]}],
            }),
        )
        with patch.object(client._session, "post", return_value=ticket_resp) as mock_post:
            assert client.issued_reservation_ids() == {"320261203502109"}
            args, kwargs = mock_post.call_args
            assert args[0] == KORAIL_MYTICKETLIST
            assert args[0].endswith("/classes/com.korail.mobile.myTicket.MyTicketNewList.do")
            assert kwargs["data"]["AppVersion"] == "7.1.5"

        rsv_resp = MagicMock(
            status_code=200,
            text=json.dumps({"strResult": "FAIL", "h_msg_cd": "P100", "h_msg_txt": "No results"}),
        )
        with patch.object(client._session, "post", return_value=rsv_resp) as mock_post:
            assert client.reservations() == []
            args, kwargs = mock_post.call_args
            assert args[0] == KORAIL_MYRESERVATIONLIST
            assert kwargs["data"]["AppVersion"] == "7.1.5"


class TestNetFunnelClient:
    def test_parse_netfunnel_response_and_enter_releases_slot(self):
        from utils.netfunnel import NetFunnelClient, parse_netfunnel_response

        code, fields, node = parse_netfunnel_response(
            "NetFunnel.gControl.result='5101:200:key=ABC123&ip=rnf2.letskorail.com&port=443&ttl=2';"
        )
        assert code == 200
        assert fields["key"] == "ABC123"
        assert node == "https://rnf2.letskorail.com"

        session = MagicMock()
        admit_resp = MagicMock(
            status_code=200,
            text="NetFunnel.gControl.result='5101:200:key=ABC123&ip=nf.letskorail.com&port=443';",
        )
        complete_resp = MagicMock(status_code=200, text="5004:200:")
        session.post.side_effect = [admit_resp, complete_resp]

        nf = NetFunnelClient(session, enabled=True)
        with nf.enter("act_8") as nf_key:
            assert nf_key == "ABC123"

        assert session.post.call_count == 2
        assert "opcode=5101" in session.post.call_args_list[0][0][0]
        assert "aid=act_8" in session.post.call_args_list[0][0][0]
        assert "opcode=5004" in session.post.call_args_list[1][0][0]
        assert "key=ABC123" in session.post.call_args_list[1][0][0]

    def test_netfunnel_stops_on_network_error(self):
        from utils.netfunnel import NetFunnelClient

        session = MagicMock()
        session.post.side_effect = RuntimeError("timeout")
        nf = NetFunnelClient(session, enabled=True)

        import pytest
        from utils.netfunnel import QueueAdmissionError
        with pytest.raises(QueueAdmissionError), nf.enter("act_8"):
            pytest.fail("No admission")
