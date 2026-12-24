"""Production Telegram ingress. Redis failure must not dispatch an unclaimed update."""
import hmac
import re

from flask import request
from redis.exceptions import RedisError

from utils.logger import get_logger, record_event

logger = get_logger(__name__)


def protect_webhook(app, storage, secret):
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret or ""):
        raise ValueError("Set TELEGRAM_WEBHOOK_SECRET (32–256 URL-safe characters)")

    @app.before_request
    def verify_telegram():
        if request.path != "/telebot" or request.method != "POST":
            return None
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(secret.encode(), supplied.encode()):
            return "", 403
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or type(data.get("update_id")) is not int:
            return "", 400
        try:
            if not storage.redis.set(f"telegram-update:{data['update_id']}", "1", nx=True, ex=172800):
                record_event(storage.redis, "telegram_duplicate")
                return "OK", 200
        except RedisError:
            logger.warning("telegram_dedup_unavailable")
            return "", 503
        return None
