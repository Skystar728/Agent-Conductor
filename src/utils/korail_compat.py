"""Korail+ 7.0.10 compatibility client and DynaPath v2 (SDK 2.0.3) implementation.

Replaces the deprecated DynaPath v1 (bEeEP...) engine rejected by Korail with
-8204 since 2026-10-21, and uses the context-aware v2 declaration envelope
(201 prefix, SHA-256 counter keystream XOR, 3-byte MAC, custom base62) with a
non-blacklisted op_id to pass Korail's WAF on protected mobile endpoints.
"""

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from datetime import datetime, timedelta
from functools import reduce
from secrets import token_bytes
from typing import List, Optional, Tuple

import requests
try:
    from curl_cffi import requests as curl_requests
except ImportError:
    curl_requests = None
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from korail2 import (
    AdultPassenger,
    ChildPassenger,
    Korail as BaseKorail,
    KorailError,
    NeedToLoginError,
    NoResultsError,
    Passenger,
    ReserveOption,
    SeniorPassenger,
    SoldOutError,
    ToddlerPassenger,
    TrainType,
)
from korail2.korail2 import Reservation, Train
from utils.logger import get_logger
from utils.netfunnel import (
    NETFUNNEL_ACTION_INQUIRY,
    NETFUNNEL_ACTION_RESERVE,
    NetFunnelClient,
)

logger = get_logger(__name__)

# TLS/HTTP2 impersonation profile matching Android Korail+ clients when curl_cffi is installed
TLS_IMPERSONATE_PROFILE = "chrome131_android"

# Constants for Korail+ 7.0.10
API_HOST = "smart.letskorail.com"
KORAIL_MOBILE = f"https://{API_HOST}:443/classes/com.korail.mobile"
KORAIL_LOGIN = f"{KORAIL_MOBILE}.login.Login"
KORAIL_LOGOUT = f"{KORAIL_MOBILE}.login.Logout"
KORAIL_SEARCH_SCHEDULE = f"{KORAIL_MOBILE}.seatMovie.ScheduleView"
KORAIL_TICKETRESERVATION = f"{KORAIL_MOBILE}.certification.TicketReservation"
KORAIL_CANCEL = f"{KORAIL_MOBILE}.reservationCancel.ReservationCancelChk"
KORAIL_MYTICKETLIST = f"{KORAIL_MOBILE}.myTicket.MyTicketNewList.do"
KORAIL_MYTICKET_SEAT = f"{KORAIL_MOBILE}.refunds.SelTicketInfo"
KORAIL_MYRESERVATIONLIST = f"{KORAIL_MOBILE}.reservation.ReservationView"
KORAIL_CODE = f"{KORAIL_MOBILE}.common.code.do"

DYNAPATH_PATHS = (
    "/classes/com.korail.mobile.certification.TicketReservation",
    "/classes/com.korail.mobile.nonMember.NonMemTicket",
    "/classes/com.korail.mobile.seatMovie.ScheduleView",
    "/classes/com.korail.mobile.seatMovie.ScheduleViewSpecial",
    "/classes/com.korail.mobile.trn.prcFare.do",
    "/classes/com.korail.mobile.login.Login",
)

# Public signing certificate DER from Korail APK for synthetic Android ID generation
_SIGNING_CERTIFICATE = bytes.fromhex(
    "3082019b30820104a00302010202044cfa0d54300d06092a864886f70d01010505003011310f300d060355040313066b6f7261696c"
    "3020170d3130313230343039343334385a180f33303130303430363039343334385a3011310f300d060355040313066b6f7261696c"
    "30819f300d06092a864886f70d010101050003818d0030818902818100c3aa266fdb468cc4e9146fc299b776c683b99baae7fd231472"
    "0ce3c9b8d245b89ddd194c0140bf22001da468c601663d17a9646259c04cdda8e1a7af1e3c0f464bbd86ed316504a2f8cac9b3031d"
    "09f931d669bc5d53a8265f5272da75e1d31147902c89eff86553186ee8afc82d7cbefac3d864c351c8f9ede027aed488ab890203010001"
    "300d06092a864886f70d0101050500038181008b9b751dc8ee0a85b63f8ed8026d3d5b501e2cdc1905c27c69ad1af8e511a003dfe2b0"
    "1fd81b94ccce0b0d6951e6df864efda0406485fd56f49d2e22819c0d63cce9286481c3844c454ed34c5ce70a55bc62f69af5f753792"
    "e61227d8c397a20f42414ebc61773daa1c65c8bba0d7a2f7b7dcbdb92ed1c8d98a0f5eabe3076f2"
)


def generate_synthetic_android_id() -> str:
    """Generate a realistic 16-hex Android ID based on HMAC-SHA256 of the Korail signing cert."""
    user_key = token_bytes(32)
    message = struct.pack(">I", len(_SIGNING_CERTIFICATE)) + _SIGNING_CERTIFICATE
    return hmac.new(user_key, message, hashlib.sha256).hexdigest()[:16]


class DynaPathV2Engine:
    """DynaPath v2 (SDK 2.0.3) declaration token generator for Korail+ 7.0.10+.

    Wire format:
      plaintext = "!v=2&es=<op_id>&ts=<ms>&st=Android&sv=2.0.3&ai=korailplus&..."
      keystream = SHA256(SECRET || LE32(nonce) || BE32(block_idx))
      ciphertext = plaintext XOR keystream
      mac3 = SHA256(SECRET || LE32(nonce) || ciphertext)[:3]
      token = "201" + custom_base62(LE32(nonce) || mac3 || ciphertext)
    """

    TOKEN_PREFIX = "201"
    # Korail+ 7.1.5 APK passes "2.0.3" to DynaPathNative.declarationToken (J0.a)
    SDK_VERSION = "2.0.3"
    APP_ID = "korailplus"
    OS_TYPE = "Android"
    OS_VERSION = "14"
    SDK_INT = 34
    DEVICE_MODEL = "SM-S928N"
    MANUFACTURER = "samsung"
    BOARD = ""
    STRONGBOX = 0
    DEFAULT_KL = "990094375841594426"

    # Build-embedded public protocol constant of the DynaPath SDK in Korail+ 7.1.5
    _SECRET = b"9a330fd663b62c5f888a7ce76ac7202d93f646b4e0bd605cd4183278ca4ca888"
    _ALPHABET = "TeFOuQBxj1qRUHwKkymSY8l3psvCzAL5tofNcihg9WDG072EZ4bVad6rJnPXIM"
    _WORD_WIDTHS = (0, 2, 3, 5, 6)

    # op_id state machine from the decompiled Korail+ 7.1.5 SDK (a.J0): success keeps the fresh
    # id, a rejection moves to a failure state. The SDK's 288904575606514493 retry id requires
    # extra data bytes we do not send (403 with the full envelope on 2026-12-24), so the
    # failure-with-reason id 674926635053674478 is used instead; it passed the live probe.
    # 893617653734745139 began 403/-2000 and is not initialized anywhere in J0's token path.
    DEFAULT_OP_ID = 533034890897565508
    RETRY_OP_ID = 674926635053674478

    def __init__(self) -> None:
        self._current_op_id = self.DEFAULT_OP_ID

    def note_result(self, ok: bool) -> None:
        """Mirror a.J0: success returns to the fresh id, rejection moves to a failure id."""
        self._current_op_id = self.DEFAULT_OP_ID if ok else self.RETRY_OP_ID

    @staticmethod
    def _b64url(value: str) -> str:
        """Encode string as unpadded URL-safe Base64."""
        return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")

    @classmethod
    def encode_declaration(cls, payload: bytes, nonce: int) -> str:
        """Encrypt and encode a v2 declaration payload into a '201'-prefixed token."""
        if not isinstance(payload, bytes) or not payload.startswith(b"!v=2&"):
            raise ValueError("A v2 declaration envelope starting with '!v=2&' is required")
        if not isinstance(nonce, int) or not (0 <= nonce < 2**32):
            raise ValueError("Nonce must be an unsigned 32-bit integer")

        nonce_le = struct.pack("<I", nonce)
        encrypted = bytearray()
        for offset in range(0, len(payload), 32):
            block_idx = struct.pack(">I", offset // 32)
            mask = hashlib.sha256(cls._SECRET + nonce_le + block_idx).digest()
            chunk = payload[offset : offset + 32]
            encrypted.extend(b ^ mask[i] for i, b in enumerate(chunk))

        mac3 = hashlib.sha256(cls._SECRET + nonce_le + bytes(encrypted)).digest()[:3]
        frame = nonce_le + mac3 + bytes(encrypted)

        parts = [cls.TOKEN_PREFIX]
        alphabet = cls._ALPHABET
        for offset in range(0, len(frame), 4):
            word = frame[offset : offset + 4]
            number = int.from_bytes(word, "big")
            width = cls._WORD_WIDTHS[len(word)]
            digits = [alphabet[0]] * width
            for i in range(width - 1, -1, -1):
                number, rem = divmod(number, 62)
                digits[i] = alphabet[rem]
            parts.append("".join(digits))
        return "".join(parts)

    def _build_envelope(self, device_id: str, ts: int, op_id: int) -> bytes:
        """Build the declaration plaintext envelope with full attestation fields.

        The real app sends mf/bd/sl/sb/kl on every declaration, not only login.
        """
        facts = [
            "!v=2",
            f"es={op_id}",
            f"ts={ts}",
            f"st={self.OS_TYPE}",
            f"sv={self.SDK_VERSION}",
            f"ai={self.APP_ID}",
            f"os={self._b64url(self.OS_VERSION)}",
            f"dm={self._b64url(self.DEVICE_MODEL)}",
            f"iid={self._b64url(device_id)}",
            f"mf={self._b64url(self.MANUFACTURER)}",
            f"bd={self._b64url(self.BOARD)}",
            f"sl={self.SDK_INT}",
            f"sb={self.STRONGBOX}",
            f"kl={self.DEFAULT_KL}",
        ]
        return "&".join(facts).encode("ascii")

    def generate_token(
        self,
        device_id: str,
        ts: Optional[int] = None,
        nonce: Optional[int] = None,
        op_id: Optional[int] = None,
    ) -> str:
        """Generate a fresh x-dynapath-m-token header value."""
        effective_op_id = self._current_op_id if op_id is None else op_id

        effective_ts = int(time.time() * 1000) if ts is None else ts
        effective_nonce = secrets.randbits(32) if nonce is None else nonce
        payload = self._build_envelope(device_id, effective_ts, effective_op_id)
        return self.encode_declaration(payload, effective_nonce)


class KorailClient(BaseKorail):
    """Subclass of korail2.Korail implementing Korail+ 7.0.10 API and DynaPath v2."""

    _device = "AD"
    _version = "440973187"
    _app_version = "7.1.5"
    _sid_key = b"2485dd54d9deaa36"
    _key = "korail1234567890"
    REQUEST_TIMEOUT = 15.0

    def __init__(
        self,
        korail_id: str,
        korail_pw: str,
        auto_login: bool = True,
        want_feedback: bool = False,
        enable_netfunnel: bool = True,
    ):
        self._using_curl_cffi = False
        if curl_requests is not None:
            try:
                self._session = curl_requests.Session(impersonate=TLS_IMPERSONATE_PROFILE)
                self._using_curl_cffi = True
            except Exception as err:
                logger.warning(f"curl_cffi Session init failed ({err}), falling back to requests.Session")
                self._session = requests.session()
        else:
            self._session = requests.session()

        self._session.headers.update(
            {
                "User-Agent": "korailtalk",
                "Accept-Encoding": "gzip",
                "Connection": "Keep-Alive",
                "Content-Type": "application/x-www-form-urlencoded",
            }
        )
        self._device_id = generate_synthetic_android_id()
        self._engine = DynaPathV2Engine()
        self._netfunnel = NetFunnelClient(self._session, enabled=enable_netfunnel)
        self.korail_id = korail_id
        self.korail_pw = korail_pw
        self.want_feedback = want_feedback
        self.logined = False
        self._idx = None

        if auto_login:
            self.login(korail_id, korail_pw)

    def close(self) -> None:
        """Close underlying HTTP session to release sockets and file descriptors."""
        session = getattr(self, "_session", None)
        if session is not None:
            try:
                session.close()
            except Exception as err:
                logger.debug(f"Failed to close Korail HTTP session: {err}")

    def logout(self) -> None:
        """Logout from Korail server with explicit timeout and clean session state."""
        try:
            data = {
                "Device": self._device,
                "Version": self._version,
                "AppVersion": self._app_version,
                "Key": self._key,
            }
            self._session.post(KORAIL_LOGOUT, data=data, timeout=self.REQUEST_TIMEOUT)
        finally:
            self.logined = False

    def _generate_sid(self, ts: int) -> str:
        plaintext = f"{self._device}{ts}".encode("utf-8")
        cipher = AES.new(self._sid_key, AES.MODE_CBC, iv=self._sid_key)
        return base64.b64encode(cipher.encrypt(pad(plaintext, 16))).decode("utf-8") + "\n"

    def _get_auth_headers_and_sid(self, url: str, include_sid: bool = True) -> Tuple[dict, Optional[str]]:
        headers = {
            "User-Agent": "korailtalk",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        sid = None
        if any(path in url for path in DYNAPATH_PATHS):
            ts = int(time.time() * 1000)
            token = self._engine.generate_token(self._device_id, ts=ts)
            headers["x-dynapath-m-token"] = token
            if include_sid:
                sid = self._generate_sid(ts)
        return headers, sid

    @staticmethod
    def _decode_response_text(response) -> str:
        """Decode response body as UTF-8 when charset is omitted/latin-1 (works with requests & curl_cffi)."""
        raw_content = getattr(response, "content", None)
        if isinstance(raw_content, (bytes, bytearray)) and raw_content:
            try:
                return raw_content.decode("utf-8")
            except UnicodeDecodeError:
                pass
        return getattr(response, "text", "") or ""

    def _parse_response_json(self, response) -> dict:
        """Parse JSON response and surface HTTP/WAF errors cleanly with status_code."""
        body_text = self._decode_response_text(response)
        try:
            payload = json.loads(body_text)
        except (ValueError, TypeError) as exc:
            err = KorailError(
                f"Invalid JSON response (HTTP {response.status_code}): {body_text[:200]}",
                f"HTTP_{response.status_code}",
            )
            err.status_code = response.status_code
            raise err from exc

        if not isinstance(payload, dict):
            err = KorailError(f"Invalid response (HTTP {response.status_code})", f"HTTP_{response.status_code}")
            err.status_code = response.status_code
            raise err
        code = payload.get("dynaPathResultCode") or payload.get("code") or f"HTTP_{response.status_code}"
        if response.status_code >= 400 or str(code) == "-2000" or (
            "strResult" not in payload
            and ("code" in payload or "dynaPathResultCode" in payload)
        ):
            msg = payload.get("message") or payload.get("h_msg_txt") or f"HTTP {response.status_code} error"
            err = KorailError(f"{msg} (code: {code})", str(code))
            err.status_code = response.status_code
            self._engine.note_result(False)
            raise err

        self._engine.note_result(True)
        return payload

    def _enc_password(self, password: str) -> Optional[str]:
        """Fetch 1-time password encryption key and encrypt with AES-CBC + double Base64."""
        r = self._session.post(KORAIL_CODE, data={"code": "app.login.cphd"}, timeout=self.REQUEST_TIMEOUT)
        j = self._parse_response_json(r)
        if j.get("strResult") == "SUCC" and j.get("app.login.cphd"):
            self._idx = str(j["app.login.cphd"]["idx"])
            key = j["app.login.cphd"]["key"]
            encrypt_key = key.encode("utf-8")
            iv = key[:16].encode("utf-8")
            cipher = AES.new(encrypt_key, AES.MODE_CBC, iv)
            padded = pad(password.encode("utf-8"), AES.block_size)
            inner = base64.b64encode(cipher.encrypt(padded))
            outer = base64.urlsafe_b64encode(inner).decode("ascii")
            lines = [outer[i : i + 76] for i in range(0, len(outer), 76)]
            return "\n".join(lines) + "\n"
        return None

    def login(self, korail_id: Optional[str] = None, korail_pw: Optional[str] = None) -> bool:
        """Login with Korail+ 7.0.10 payload specs."""
        if korail_id is not None:
            self.korail_id = korail_id
        if korail_pw is not None:
            self.korail_pw = korail_pw

        if not self.korail_id or not self.korail_pw:
            self.logined = False
            return False

        clean_id = str(self.korail_id).strip()
        if "@" in clean_id:
            input_flg = "5"
        elif clean_id.replace("-", "").isdigit() and len(clean_id.replace("-", "")) in (10, 11):
            input_flg = "4"
            clean_id = clean_id.replace("-", "")
        else:
            input_flg = "2"

        encrypted_pw = self._enc_password(self.korail_pw)
        if not encrypted_pw:
            logger.error("Failed to obtain encryption key for Korail login")
            self.logined = False
            return False

        headers, _ = self._get_auth_headers_and_sid(KORAIL_LOGIN, include_sid=False)
        data = {
            "Device": self._device,
            "Version": self._version,
            "AppVersion": self._app_version,
            "Key": self._key,
            "txtInputFlg": input_flg,
            "txtMemberNo": clean_id,
            "txtPwd": encrypted_pw,
            "checkValidPw": "Y",
            "idx": self._idx,
        }

        r = self._session.post(KORAIL_LOGIN, data=data, headers=headers, timeout=self.REQUEST_TIMEOUT)
        if r.status_code == 403:
            self.logined = False
            self._parse_response_json(r)
        body_text = self._decode_response_text(r)
        try:
            j = json.loads(body_text)
        except (ValueError, TypeError):
            self.logined = False
            logger.warning(f"Korail login failed with non-JSON response (HTTP {r.status_code}): {body_text[:200]}")
            return False

        if str(j.get("dynaPathResultCode") or j.get("code")) == "-2000":
            self.logined = False
            self._engine.note_result(False)
            raise KorailError("Access denied (-2000)", "-2000")
        if j.get("strResult") == "SUCC" and j.get("strMbCrdNo"):
            self._key = j.get("Key", self._key)
            self.membership_number = j.get("strMbCrdNo")
            self.name = j.get("strCustNm")
            self.email = j.get("strEmailAdr")
            self.logined = True
            return True

        self.logined = False
        msg_cd = j.get("h_msg_cd") or j.get("dynaPathResultCode") or j.get("code") or f"HTTP_{r.status_code}"
        msg_txt = j.get("h_msg_txt") or j.get("message") or ""
        logger.warning(f"Korail login rejected (HTTP {r.status_code}): [{msg_cd}] {msg_txt}")
        return False

    def search_train(
        self,
        dep: str,
        arr: str,
        date: Optional[str] = None,
        time_str: Optional[str] = None,
        train_type: TrainType = TrainType.ALL,
        passengers: Optional[List[Passenger]] = None,
        include_no_seats: bool = False,
        include_waiting_list: bool = False,
    ) -> List[Train]:
        """Search trains with Korail+ 7.0.10 POST form body and DynaPath v2 token."""
        kst_now = datetime.utcnow() + timedelta(hours=9)
        if date is None:
            date = kst_now.strftime("%Y%m%d")
        if time_str is None:
            time_str = kst_now.strftime("%H%M%S")

        if passengers is None:
            passengers = [AdultPassenger()]

        passengers = Passenger.reduce(passengers)

        adult_count = reduce(lambda a, b: a + b.count, [x for x in passengers if isinstance(x, AdultPassenger)], 0)
        child_count = reduce(lambda a, b: a + b.count, [x for x in passengers if isinstance(x, ChildPassenger)], 0)
        toddler_count = reduce(lambda a, b: a + b.count, [x for x in passengers if isinstance(x, ToddlerPassenger)], 0)
        senior_count = reduce(lambda a, b: a + b.count, [x for x in passengers if isinstance(x, SeniorPassenger)], 0)

        url = KORAIL_SEARCH_SCHEDULE
        headers, _ = self._get_auth_headers_and_sid(url, include_sid=False)
        data = {
            "Device": self._device,
            "Version": self._version,
            "AppVersion": self._app_version,
            "Sid": "",
            "txtMenuId": "11",
            "radJobId": "1",
            "selGoTrain": train_type,
            "txtTrnGpCd": train_type,
            "txtGoStart": dep,
            "txtGoEnd": arr,
            "txtGoAbrdDt": date,
            "txtGoHour": time_str,
            "txtPsgFlg_1": str(adult_count),
            "txtPsgFlg_2": str(child_count + toddler_count),
            "txtPsgFlg_3": str(senior_count),
            "txtPsgFlg_4": "0",
            "txtPsgFlg_5": "0",
            "txtSeatAttCd_2": "000",
            "txtSeatAttCd_3": "000",
            "txtSeatAttCd_4": "015",
            "ebizCrossCheck": "N",
            "srtCheckYn": "N",
            "rtYn": "N",
            "adjStnScdlOfrFlg": "N",
            "mbCrdNo": self.membership_number or "",
        }

        with self._netfunnel.enter(NETFUNNEL_ACTION_INQUIRY) as nf_key:
            if nf_key:
                data["nfKey"] = nf_key
            r = self._session.post(url, data=data, headers=headers, timeout=self.REQUEST_TIMEOUT)
        j = self._parse_response_json(r)

        if self._result_check(j):
            train_infos = j.get("trn_infos", {}).get("trn_info", [])
            trains = [Train(info) for info in train_infos]

            filter_fns = [lambda x: x.has_seat()]
            if include_no_seats:
                filter_fns.append(lambda x: not x.has_seat())
            if include_waiting_list:
                filter_fns.append(lambda x: x.has_waiting_list())

            trains = [t for t in trains if any(f(t) for f in filter_fns)]
            if not trains:
                raise NoResultsError()

            return trains

    def reserve(
        self,
        train: Train,
        passengers: Optional[List[Passenger]] = None,
        option: ReserveOption = ReserveOption.GENERAL_FIRST,
        try_waiting: bool = False,
    ) -> Optional[Reservation]:
        """Reserve train ticket with Korail+ 7.0.10 POST form body and DynaPath v2 token."""
        reserving_seat = True
        seat_type = None
        try:
            if train.has_seat() is False:
                raise SoldOutError()
            elif option == ReserveOption.GENERAL_ONLY:
                if train.has_general_seat():
                    seat_type = "1"
                else:
                    raise SoldOutError()
            elif option == ReserveOption.SPECIAL_ONLY:
                if train.has_special_seat():
                    seat_type = "2"
                else:
                    raise SoldOutError()
            elif option == ReserveOption.GENERAL_FIRST:
                if train.has_general_seat():
                    seat_type = "1"
                else:
                    seat_type = "2"
            elif option == ReserveOption.SPECIAL_FIRST:
                if train.has_special_seat():
                    seat_type = "2"
                else:
                    seat_type = "1"
        except SoldOutError as e:
            if try_waiting and option != ReserveOption.SPECIAL_ONLY and train.has_general_waiting_list():
                reserving_seat = False
                seat_type = "1"
            else:
                raise e

        if passengers is None:
            passengers = [AdultPassenger()]

        passengers = Passenger.reduce(passengers)
        cnt = reduce(lambda x, y: x + y.count, passengers, 0)
        url = KORAIL_TICKETRESERVATION
        headers, _ = self._get_auth_headers_and_sid(url, include_sid=False)
        data = {
            "Device": self._device,
            "Version": self._version,
            "AppVersion": self._app_version,
            "Key": self._key,
            "txtGdNo": "",
            "txtJobId": "1101" if reserving_seat else "1102",
            "txtTotPsgCnt": str(cnt),
            "txtSeatAttCd1": "000",
            "txtSeatAttCd2": "000",
            "txtSeatAttCd3": "000",
            "txtSeatAttCd4": "015",
            "txtSeatAttCd5": "000",
            "hidFreeFlg": "N",
            "txtStndFlg": "N",
            "txtMenuId": "11",
            "txtSrcarCnt": "0",
            "txtJrnyCnt": "1",
            "txtJrnySqno1": "001",
            "txtJrnyTpCd1": "11",
            "txtDptDt1": train.dep_date,
            "txtDptRsStnCd1": train.dep_code,
            "txtDptTm1": train.dep_time,
            "txtArvRsStnCd1": train.arr_code,
            "txtTrnNo1": train.train_no,
            "txtRunDt1": train.run_date,
            "txtTrnClsfCd1": train.train_type,
            "txtPsrmClCd1": seat_type,
            "txtTrnGpCd1": train.train_group,
            "txtChgFlg1": "",
            "txtJrnySqno2": "",
            "txtJrnyTpCd2": "",
            "txtDptDt2": "",
            "txtDptRsStnCd2": "",
            "txtDptTm2": "",
            "txtArvRsStnCd2": "",
            "txtTrnNo2": "",
            "txtRunDt2": "",
            "txtTrnClsfCd2": "",
            "txtPsrmClCd2": "",
            "txtChgFlg2": "",
        }

        for idx, psg in enumerate(passengers, 1):
            data.update(psg.get_dict(idx))

        with self._netfunnel.enter(NETFUNNEL_ACTION_RESERVE) as nf_key:
            if nf_key:
                data["nfKey"] = nf_key
            r = self._session.post(url, data=data, headers=headers, timeout=self.REQUEST_TIMEOUT)
        j = self._parse_response_json(r)
        if self._result_check(j):
            rsv_id = j.get("h_pnr_no")
            if rsv_id:
                rsvlist = [x for x in self.reservations() if x.rsv_id == rsv_id]
                if len(rsvlist) == 1:
                    return rsvlist[0]
            return None

    def issued_reservation_ids(self):
        """Read only explicit PNRs. The upstream Ticket model discards this field."""
        response = self._session.post(KORAIL_MYTICKETLIST, data={
            "Device": self._device, "Version": self._version,
            "AppVersion": self._app_version, "Key": self._key,
            "txtIndex": "1", "h_page_no": "1", "txtDeviceId": "",
            "h_abrd_dt_from": "", "h_abrd_dt_to": "",
        }, timeout=self.REQUEST_TIMEOUT)
        data = self._parse_response_json(response)
        if data.get("strResult") != "SUCC":
            raise ValueError("Ticket list unavailable")
        ids = set()
        for item in data["reservation_list"]:
            for ticket in item["ticket_list"]:
                for train in ticket["train_info"]:
                    pnr = train.get("h_pnr_no") or ticket.get("h_pnr_no") or item.get("h_pnr_no")
                    if pnr:
                        ids.add(str(pnr).strip())
        return ids

    def reservations(self):
        """Preserve HTTP errors when reading outstanding reservations."""
        response = self._session.post(KORAIL_MYRESERVATIONLIST, data={
            "Device": self._device, "Version": self._version,
            "AppVersion": self._app_version, "Key": self._key,
        }, timeout=self.REQUEST_TIMEOUT)
        data = self._parse_response_json(response)
        try:
            if self._result_check(data):
                return [Reservation(train) for journey in data["jrny_infos"]["jrny_info"]
                        for train in journey["train_infos"]["train_info"]]
        except NoResultsError:
            return []
        raise ValueError("Reservation list unavailable")

    def cancel(self, rsv: Reservation) -> bool:
        """Cancel an unpaid reservation using Korail+ 7.0.10 POST form body."""
        data = {
            "Device": self._device,
            "Version": self._version,
            "AppVersion": self._app_version,
            "Key": self._key,
            "txtPnrNo": rsv.rsv_id,
            "txtJrnySqno": getattr(rsv, "journey_no", "001") or "001",
            "txtJrnyCnt": getattr(rsv, "journey_cnt", "01") or "01",
            "hidRsvChgNo": getattr(rsv, "rsv_chg_no", "00000") or "00000",
        }
        r = self._session.post(KORAIL_CANCEL, data=data, timeout=self.REQUEST_TIMEOUT)
        j = self._parse_response_json(r)
        return bool(self._result_check(j))


# Backward-compatible alias for callers importing KorailClient708
KorailClient708 = KorailClient
