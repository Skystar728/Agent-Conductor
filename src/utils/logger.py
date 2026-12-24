"""
Centralized logging configuration for the application.

Provides structured logging with consistent formatting across all modules.
"""
import json
import re
import logging
import sys
import time
from datetime import datetime, timezone, timedelta
from typing import Optional

from config.settings import settings

KST = timezone(timedelta(hours=9))


def kst_converter(*args):
    """Convert timestamp to KST (UTC+9) for logging."""
    ts = args[-1] if args else time.time()
    dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(KST)
    return dt.timetuple()


# Enforce KST formatting across all loggers globally
logging.Formatter.converter = staticmethod(kst_converter)


class RedactedFormatter(logging.Formatter):
    def format(self, record):
        message = super().format(record)
        for secret in (settings.TELEGRAM_BOT_TOKEN, settings.ADMIN_PASSWORD,
                       settings.TRAIN_ADMIN_PASSWORD, settings.TELEGRAM_WEBHOOK_SECRET):
            if secret:
                message = message.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)(password|korail_pw|token|secret|reservationId)=([^&\s]+)",
                      r"\1=[REDACTED]", message)


class LoggerFactory:
    """Factory for creating configured loggers."""

    _configured = False

    @classmethod
    def configure_root_logger(cls) -> None:
        """Configure the root logger with application settings."""
        if cls._configured:
            return

        logging.basicConfig(
            level=getattr(logging, settings.LOG_LEVEL),
            format=settings.LOG_FORMAT,
            handlers=[
                logging.StreamHandler(sys.stdout)
            ]
        )

        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.StreamHandler) and handler.stream is sys.stdout:
                handler.setFormatter(RedactedFormatter(settings.LOG_FORMAT))

        # Suppress noisy third-party library logs
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        logging.getLogger("requests").setLevel(logging.WARNING)

        cls._configured = True

    @classmethod
    def set_log_level(cls, level: str) -> None:
        """Dynamically change the root logger level at runtime."""
        numeric_level = getattr(logging, level.upper(), logging.INFO)
        logging.getLogger().setLevel(numeric_level)

    @classmethod
    def get_logger(cls, name: str) -> logging.Logger:
        """
        Get a logger with the specified name.

        Args:
            name: Logger name (typically __name__ of the module)

        Returns:
            Configured logger instance
        """
        cls.configure_root_logger()
        return logging.getLogger(name)


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """
    Convenience function to get a logger.

    Args:
        name: Logger name (defaults to 'train_agent' if not specified)

    Returns:
        Configured logger instance

    Example:
        >>> logger = get_logger(__name__)
        >>> logger.info("Starting reservation process")
    """
    return LoggerFactory.get_logger(name or 'train_agent')


def record_event(redis, event):
    """Fixed event names only. Accounting failures must not change application state."""
    logger = get_logger("operations")
    logger.info(json.dumps({"event": event}, separators=(",", ":")))
    try:
        key = "operations:" + datetime.now(KST).strftime("%Y%m%d")
        with redis.pipeline() as pipe:
            pipe.hincrby(key, event, 1).expire(key, 14 * 86400).execute()
    except Exception:
        logger.warning("event_counter_unavailable")
