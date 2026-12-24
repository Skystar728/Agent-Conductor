"""
Application entry point for Agent-Conductor.
"""
import os
import sys
from flask import Flask
from flask_restful import Api

from config.settings import settings
from storage.redis import RedisStorage
from services.waitlist import Waitlist
from services.trip_alerts import TripAlerts
from services.multi_reservation_reminder_service import MultiReservationReminderService
from services import (
    TelegramService,
    ReservationService,
    PaymentReminderService,
    AIAgentService,
)
from api import TelegramWebhook
from api.webhook_guard import protect_webhook
from services.reservation_events import ReservationEvents
from utils.logger import get_logger, LoggerFactory

# Configure logging
logger = get_logger(__name__)

# Validate settings
try:
    settings.validate()
except ValueError as e:
    logger.error(f"Configuration error: {e}")
    sys.exit(1)

# Set recursion limit
sys.setrecursionlimit(settings.RECURSION_LIMIT)

# Create Flask application
application = Flask(__name__)
application.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
api = Api(application)

# Initialize storage (Redis)
try:
    storage = RedisStorage()
    logger.info("✅ Redis storage initialized successfully")
    # Restore debug mode from Redis
    if storage.is_debug_mode():
        LoggerFactory.set_log_level("DEBUG")
except Exception as e:
    logger.error(f"❌ Failed to initialize Redis storage: {e}")
    logger.error("Please ensure Redis is running and accessible")
    sys.exit(1)

protect_webhook(application, storage, settings.TELEGRAM_WEBHOOK_SECRET)

# Initialize services
telegram_service = TelegramService(settings.TELEGRAM_BOT_TOKEN)
try:
    telegram_service.setup_bot_commands()
except Exception as e:
    logger.warning(f"Could not register Telegram bot commands: {e}")

reservation_service = ReservationService(storage, telegram_service)
reservation_service.cleanup_stale_reservations()
payment_reminder_service = PaymentReminderService(storage, telegram_service, reservation_service)
ai_agent_service = AIAgentService(storage)

# Configure API resources with dependency injection
api.add_resource(
    TelegramWebhook,
    '/telebot',
    resource_class_kwargs={
        'storage': storage,
        'telegram_service': telegram_service,
        'reservation_service': reservation_service,
        'payment_reminder_service': payment_reminder_service,
        'ai_agent_service': ai_agent_service,
    }
)

logger.info("="*60)
logger.info("Agent-Conductor: Autonomous Rail Journey Orchestrator")
logger.info("="*60)
logger.info(f"Flask host: {settings.FLASK_HOST}")
logger.info(f"Flask port: {settings.FLASK_PORT}")
logger.info(f"Debug mode: {settings.FLASK_DEBUG}")
logger.info(f"Log level: {settings.LOG_LEVEL}")
logger.info(f"Redis: {settings.REDIS_HOST}:{settings.REDIS_PORT}/{settings.REDIS_DB}")
logger.info(
    f"Search interval: {settings.KORAIL_SEARCH_MIN_INTERVAL}~"
    f"{settings.KORAIL_SEARCH_MAX_INTERVAL}s"
)
logger.info(f"Reminder interval: {settings.PAYMENT_REMINDER_INTERVAL_SECONDS}s")
logger.info("="*60)

if __name__ == '__main__':
    if not settings.FLASK_DEBUG or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        Waitlist(storage, telegram_service).start()
        TripAlerts(storage, telegram_service).start()
        payment_reminder_service.restore_reminders()
        multi_reminders = MultiReservationReminderService(storage, telegram_service)
        ReservationEvents(storage, telegram_service, payment_reminder_service, multi_reminders,
                          cleanup=reservation_service.cleanup_stale_reservations).start()
        for status in storage.get_all_multi_reservation_statuses():
            if not status.manually_stopped:
                multi_reminders.start_reminders(status.chat_id)
    logger.info("Starting Flask application...")
    application.run(
        debug=settings.FLASK_DEBUG,
        host=settings.FLASK_HOST,
        port=settings.FLASK_PORT,
        threaded=True
    )
