"""Korail NetFunnel (nf.letskorail.com) queue admission client.

Matches Korail+ 7.0.10 mobile queue flow:
  - acquire:  POST /ts.wseq?opcode=5101&sid=service_1&aid=<action>
  - poll:     POST /ts.wseq?opcode=5002&key=<key>   (while code in 201, 202)
  - complete: POST /ts.wseq?opcode=5004&key=<key>
"""

import re
import time
from contextlib import contextmanager
from typing import Dict, Optional, Tuple
from urllib.parse import urlencode

from utils.logger import get_logger

logger = get_logger(__name__)

NETFUNNEL_BASE_URL = "https://nf.letskorail.com"
NETFUNNEL_SERVICE_ID = "service_1"
NETFUNNEL_ACTION_INQUIRY = "act_8"
NETFUNNEL_ACTION_RESERVE = "act_14"
NETFUNNEL_ACTION_RESERVE_PEAK = "act_14_2"

_NODE_HOST_RE = re.compile(r"^(?:nf|rnf[1-9][0-9]?)\.letskorail\.com$")
_RESPONSE_RE = re.compile(r"(?:^|['\"])(?:[0-9]+:)?([+-]?\d+):([^'\";]*)")


def parse_netfunnel_response(text: str) -> Tuple[Optional[int], Dict[str, str], str]:
    """Parse a NetFunnel response body into (code, fields, redirect_node_url)."""
    match = _RESPONSE_RE.search((text or "").strip())
    if not match:
        return None, {}, ""
    try:
        code = int(match.group(1))
    except ValueError:
        return None, {}, ""

    fields: Dict[str, str] = {}
    for pair in match.group(2).split("&"):
        k, sep, v = pair.partition("=")
        if sep:
            fields[k] = v

    host = fields.get("ip", "")
    port = fields.get("port", "")
    node_url = f"https://{host}" if port == "443" and _NODE_HOST_RE.match(host) else ""
    return code, fields, node_url


class QueueAdmissionError(RuntimeError):
    """No explicit queue admission was received."""


class NetFunnelClient:
    """Require positive admission before entering a protected operation."""

    HEADERS = {
        "User-Agent": "korailtalk",
        "Accept-Encoding": "gzip",
        "Connection": "Keep-Alive",
        "Accept-Charset": "UTF-8",
        "Context_Type": "application/x-www-form-urlencoded;charset=UTF-8",
        "Content-Type": "application/x-www-form-urlencoded",
    }

    def __init__(
        self,
        session,
        base_url: str = NETFUNNEL_BASE_URL,
        timeout: float = 3.0,
        wait_limit: float = 15.0,
        enabled: bool = True,
    ):
        self._session = session
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.wait_limit = wait_limit
        self.enabled = enabled

    def _post(self, url: str) -> str:
        resp = self._session.post(url, data=b"", headers=self.HEADERS, timeout=self.timeout)
        if getattr(resp, "status_code", 200) == 403:
            raise PermissionError("NetFunnel HTTP 403")
        if getattr(resp, "status_code", 200) != 200:
            raise RuntimeError(f"NetFunnel HTTP {resp.status_code}")
        return resp.text

    def _complete(self, key: str, node_url: str = "") -> None:
        if not key:
            return
        base = (node_url or self.base_url).rstrip("/")
        url = f"{base}/ts.wseq?{urlencode({'opcode': '5004', 'key': key})}"
        try:
            self._post(url)
        except Exception as err:
            logger.warning("queue_release_failed error=%s", type(err).__name__)

    @contextmanager
    def enter(self, action: str):
        """Acquire a NetFunnel slot before calling a protected endpoint, and release after."""
        if not self.enabled:
            yield ""
            return

        started = time.monotonic()
        key = ""
        node_url = ""
        params = {"opcode": "5101", "sid": NETFUNNEL_SERVICE_ID, "aid": action}

        try:
            while True:
                if time.monotonic() - started >= self.wait_limit:
                    raise QueueAdmissionError("Queue wait expired")
                base = (node_url or self.base_url).rstrip("/")
                url = f"{base}/ts.wseq?{urlencode(params)}"
                raw = self._post(url)
                code, fields, next_node = parse_netfunnel_response(raw)
                if next_node:
                    node_url = next_node
                if fields.get("key"):
                    key = fields["key"]

                if not fields.get("key", "").strip() or time.monotonic() - started >= self.wait_limit:
                    raise QueueAdmissionError("Queue admission unavailable")
                if code == 200:
                    break
                if code in (201, 202) and key:
                    try:
                        ttl = max(1, min(10, int(fields.get("ttl", "1"))))
                    except ValueError:
                        ttl = 1
                    remaining = self.wait_limit - (time.monotonic() - started)
                    if remaining <= 0:
                        raise QueueAdmissionError("Queue wait expired")
                    time.sleep(min(ttl, remaining))
                    params = {"opcode": "5002", "key": key}
                    continue
                raise QueueAdmissionError("Queue admission denied")
        except (PermissionError, QueueAdmissionError):
            raise
        except Exception:
            raise QueueAdmissionError("Queue unavailable") from None

        try:
            yield key
        finally:
            self._complete(key, node_url)
