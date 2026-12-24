"""Payment reminder service."""
import time
import requests
import threading
from enum import Enum

from config.settings import settings
from models import PaymentStatus
from models.deadlines import seconds_left, now_kst
from storage.base import StorageInterface
from services.telegram_service import TelegramService, MessageTemplates
from services.trip_alerts import link_rows
from telegramBot.messages import Messages
from utils.logger import get_logger

from typing import Optional, TYPE_CHECKING
if TYPE_CHECKING:
    from services.reservation_service import ReservationService

logger = get_logger(__name__)


class PaymentVerification(str, Enum):
    PAID = "PAID"
    UNPAID = "UNPAID"
    UNKNOWN = "UNKNOWN"


class PaymentReminderService:
    """Remind users without cancelling reservations or restarting searches."""

    def __init__(
        self,
        storage: StorageInterface,
        telegram_service: TelegramService,
        reservation_service: Optional['ReservationService'] = None
    ):
        """
        Initialize payment reminder service.

        Args:
            storage: Storage interface for tracking payment status
            telegram_service: Telegram service for sending reminders
            reservation_service: Legacy injection, never used to restart searches
        """
        self.storage = storage
        self.telegram = telegram_service
        self.reservation_service = reservation_service
        self.interval_seconds = settings.PAYMENT_REMINDER_INTERVAL_SECONDS

    def start_reminders(self, chat_id: int, reservation_id: Optional[str] = None, credentials=None, deadline=None) -> None:
        """
        Start sending payment reminders to a user (in background thread).

        Sends reminders at configured intervals until:
        - User confirms payment
        - Timeout expires

        Args:
            chat_id: Telegram chat ID to send reminders to
        """
        # Keep credentials only in this timer, never in the payment record.
        existing_status = self.storage.get_payment_status(chat_id)
        if (existing_status and existing_status.reminder_active
                and existing_status.reservation_id == reservation_id
                and existing_status.deadline == deadline):
            logger.warning(
                f"Reminder already active for chat_id={chat_id}, skipping duplicate"
            )
            return

        # Initialize payment status
        payment_status = PaymentStatus(
            chat_id=chat_id,
            completed=False,
            reservation_time=now_kst(),
            deadline=deadline,
            reservation_id=reservation_id,
            reminder_active=True
        )
        self.storage.save_payment_status(payment_status)

        if deadline is None:
            # Accept explicit user confirmation, but never fabricate an expiry.
            return

        # A deadline hours away must not extend credential lifetime beyond the old reminder window.
        if seconds_left(deadline) > settings.PAYMENT_TIMEOUT_MINUTES * 60:
            credentials = None
        self._start_timer(payment_status, credentials)

    def restore_reminders(self):
        """Recover deadlines without persisting credentials or attempting a fresh login."""
        for status in self.storage.get_all_payment_statuses():
            if status.reminder_active and not status.completed and status.deadline:
                self._start_timer(status, None)

    def _start_timer(self, payment_status, credentials):
        thread = threading.Thread(
            target=self._reminder_loop,
            args=(payment_status.chat_id, payment_status.reservation_time, credentials),
            daemon=True
        )
        thread.start()

    def deactivate_reminders(self, chat_id: int) -> None:
        """Deactivate payment reminders for a chat ID."""
        payment_status = self.storage.get_payment_status(chat_id)
        if payment_status:
            payment_status.reminder_active = False
            self.storage.save_payment_status(payment_status)
            logger.info(f"Payment reminders deactivated for chat_id={chat_id}")

    def stop_reminders(self, chat_id: int) -> None:
        """Alias for deactivate_reminders."""
        self.deactivate_reminders(chat_id)

    def _reminder_loop(self, chat_id: int, started_at=None, credentials=None) -> None:
        """
        Reminder loop that runs in background thread.

        Args:
            chat_id: Telegram chat ID
        """
        try:
            while True:
                status = self.storage.get_payment_status(chat_id)
                if not self._active(status, started_at) or not status.deadline:
                    return
                remaining = seconds_left(status.deadline)
                if not remaining:
                    break
                # Avoid repeated 30-second messages hours before the deadline.
                if remaining > 600:
                    time.sleep(min(60, remaining - 600))
                    continue
                time.sleep(min(max(1, self.interval_seconds), remaining))
                status = self.storage.get_payment_status(chat_id)
                if not self._active(status, started_at):
                    return
                remaining = seconds_left(status.deadline)
                if remaining:
                    self._send_reminder(chat_id, *divmod(remaining, 60))

            result = self._verify_korail_payment(status.reservation_id, credentials)
            current = self.storage.get_payment_status(chat_id)
            if not self._active(current, status.reservation_time) or current.reservation_id != status.reservation_id:
                return
            current.verification = result.value
            current.completed = result is PaymentVerification.PAID
            current.reminder_active = False
            self.storage.save_payment_status(current)
            self.storage.reset_retry_count(chat_id)
            self.storage.delete_last_search_params(chat_id)
            if current.completed:
                self.telegram.send_message(chat_id, "✅ 해당 예약번호의 발권을 확인했습니다.")
            else:
                reason = ("해당 예약이 미결제 상태입니다." if result is PaymentVerification.UNPAID
                          else "결제 여부를 확인하지 못했습니다.")
                self.telegram.send_message(
                    chat_id, f"{reason} 코레일+에서 예약과 발권 내역을 확인해 주세요. "
                    "봇은 예약을 취소하거나 탐색을 다시 시작하지 않습니다.",
                    reply_markup={"inline_keyboard": link_rows()},
                )

        except Exception as e:
            logger.error(f"Error in reminder loop for chat_id={chat_id}: {e}", exc_info=True)

    # Test compatibility alias
    _send_reminder_loop = _reminder_loop

    def check_payment_completed(self, chat_id: int) -> bool:
        """
        Check if payment has been completed for a chat ID.

        Args:
            chat_id: Telegram chat ID

        Returns:
            True if payment completed, False otherwise
        """
        try:
            # Try internal storage first
            payment_status = self.storage.get_payment_status(chat_id)
            if payment_status and payment_status.completed:
                return True

            # Also check via API (for compatibility)
            callback_url = f"{settings.CALLBACK_BASE_URL}/check_payment"
            params = {"chatId": chat_id}
            response = requests.get(callback_url, params=params, verify=False, timeout=5)
            return response.json().get('completed', False)

        except Exception as e:
            logger.error(f"Error checking payment status for chat_id={chat_id}: {e}")
            return False

    def confirm_payment(self, chat_id: int) -> None:
        """
        Mark payment as confirmed for a chat ID and send confirmation immediately.

        Args:
            chat_id: Telegram chat ID
        """
        payment_status = self.storage.get_payment_status(chat_id)
        if payment_status:
            payment_status.completed = True
            payment_status.reminder_active = False
            self.storage.save_payment_status(payment_status)
            logger.info(f"Payment confirmed for chat_id={chat_id}")
        else:
            # Create new status if not exists
            payment_status = PaymentStatus(
                chat_id=chat_id,
                completed=True,
                reminder_active=False
            )
            self.storage.save_payment_status(payment_status)

        # Clear retry count and backup params on successful confirmation
        self.storage.reset_retry_count(chat_id)
        self.storage.delete_last_search_params(chat_id)

        # Security: Wipe stored credentials immediately after payment is confirmed
        self.storage.clear_user_credentials(chat_id)

        # Send completion message immediately
        self._send_completion_message(chat_id)

    @staticmethod
    def _create_korail_client(username: str, password: str):
        """Create Korail client with UTF-8 response encoding hook attached."""
        from utils.korail_compat import KorailClient708
        korail = KorailClient708(username, password, auto_login=False)
        try:
            if hasattr(korail, '_session') and hasattr(korail._session, 'hooks'):
                def _fix_encoding(response, *args, **kwargs):
                    if response.encoding in ("ISO-8859-1", "latin-1", None):
                        response.encoding = "utf-8"
                    return response
                korail._session.hooks.setdefault('response', []).append(_fix_encoding)
        except Exception as e:
            logger.debug(f"Failed to attach encoding hook: {e}")
        return korail

    @staticmethod
    def _active(status, started_at):
        return bool(status and status.reminder_active and not status.completed
                    and (started_at is None or status.reservation_time == started_at))

    def _verify_korail_payment(self, reservation_id, credentials) -> PaymentVerification:
        """Absence from the ticket list never proves non-payment."""
        if not reservation_id or not credentials:
            return PaymentVerification.UNKNOWN
        client = None
        try:
            client = self._create_korail_client(credentials.korail_id, credentials.korail_pw)
            if not client.login():
                return PaymentVerification.UNKNOWN
            issued = client.issued_reservation_ids()
            if reservation_id in issued:
                return PaymentVerification.PAID
            if any(r.rsv_id == reservation_id for r in client.reservations()):
                return PaymentVerification.UNPAID
        except Exception as exc:
            logger.warning("Payment verification unavailable (%s)", type(exc).__name__)
        finally:
            if client is not None:
                client.close()
        return PaymentVerification.UNKNOWN

    def _send_reminder(self, chat_id: int, minutes: int, seconds: int) -> None:
        """Send a payment reminder message."""
        message = MessageTemplates.payment_reminder(minutes, seconds)
        self.telegram.send_message(chat_id, message, reply_markup={"inline_keyboard": link_rows(confirm_payment=True)})
        logger.debug(f"Sent payment reminder to chat_id={chat_id}, remaining={minutes}m {seconds}s")

    def _send_completion_message(self, chat_id: int) -> None:
        """Send reminder stopped message (user sent a message)."""
        self.telegram.send_message(chat_id, Messages.PAYMENT_REMINDER_STOPPED, reply_markup={"inline_keyboard": link_rows()})
        logger.info(f"Sent reminder stopped message to chat_id={chat_id}")
