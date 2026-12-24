"""Telegram webhook API endpoint."""
from services.payment_actions import PREFIX, confirmation, payment_rows
from services.trip_alerts import link_rows
from flask import request, make_response
from flask_restful import Resource

from storage.base import StorageInterface
from services import TelegramService, ReservationService, PaymentReminderService, MultiReservationReminderService
from handlers import CommandHandler, ConversationHandler
from models import UserProgress
from utils.logger import get_logger

logger = get_logger(__name__)


class TelegramWebhook(Resource):
    """
    Flask-RESTful resource for handling Telegram webhook callbacks.

    This replaces the old Index class from telebotApiHandler.py
    """

    def __init__(
        self,
        storage: StorageInterface,
        telegram_service: TelegramService,
        reservation_service: ReservationService,
        payment_reminder_service: PaymentReminderService,
        ai_agent_service=None,
        **kwargs
    ):
        """
        Initialize webhook handler.

        Args:
            storage: Storage interface
            telegram_service: Telegram messaging service
            reservation_service: Reservation service
            payment_reminder_service: Payment reminder service
        """
        super().__init__(**kwargs)
        self.storage = storage
        self.telegram = telegram_service
        self.reservation = reservation_service
        self.payment_reminder = payment_reminder_service
        if hasattr(self.payment_reminder, 'reservation_service') and self.payment_reminder.reservation_service is None:
            self.payment_reminder.reservation_service = self.reservation

        # Initialize multi-reservation reminder service (singleton for thread tracking)
        self.multi_reminder = MultiReservationReminderService(storage, telegram_service)

        # Initialize handlers
        self.command_handler = CommandHandler(
            storage, telegram_service, reservation_service, payment_reminder_service
        )
        self.conversation_handler = ConversationHandler(
            storage, telegram_service, reservation_service,
            ai_agent_service=ai_agent_service
        )

    def post(self):
        """
        Handle POST request from Telegram webhook.

        This is called when users send messages to the bot.
        """
        try:
            data = request.json

            # Ignore edited messages and chat member updates
            if "edited_message" in data or "my_chat_member" in data:
                return make_response("OK")

            # Handle callback_query (inline button clicks) or standard messages
            if "callback_query" in data:
                try:
                    callback = data["callback_query"]
                    callback_id = callback.get("id")
                    message = callback.get("message", {})
                    chat_id = int(message.get("chat", {}).get("id"))
                    text = str(callback.get("data", "")).strip()

                    logger.info("telegram_callback_received")

                    # Acknowledge callback immediately to clear Telegram loading spinner
                    if callback_id:
                        self.telegram.answer_callback_query(callback_id)
                except Exception as e:
                    logger.error(f"Invalid callback_query format: {e}")
                    return make_response("OK")
            elif "message" in data:
                # Extract standard text message
                try:
                    message = data['message']
                    text = message.get('text', '').strip()
                    chat_id = int(message['chat']['id'])
                    message_id = message.get('message_id')
                except (KeyError, ValueError) as e:
                    logger.error(f"Invalid message format: {e}")
                    return make_response("OK")

                # Get user session early to check if this is password input
                session = self.storage.get_user_session(chat_id)
                is_password_input = bool(
                    session and session.in_progress and session.last_action == UserProgress.ID_INPUT_SUCCESS
                    and text.strip() not in ("Y", "y", "예", "네", "N", "n", "아니오", "취소", "CANCEL")
                )

                if is_password_input or self.storage.is_waiting_for_admin_password(chat_id):
                    logger.info(f"Received message from chat_id={chat_id}: [PROTECTED_PASSWORD]")
                    # Stage 4: Delete user's plain-text password from Telegram chat immediately
                    if message_id:
                        self.telegram.delete_message(chat_id, message_id)
                else:
                    logger.info("telegram_message_received")
            else:
                return make_response("OK")

            # Session already fetched above (or fetch if not present)
            if 'session' not in locals() or session is None:
                session = self.storage.get_user_session(chat_id)
            in_progress = session.in_progress if session else False
            progress_num = session.last_action if session else 0

            logger.debug(
                f"chat_id={chat_id}, in_progress={in_progress}, "
                f"progress={progress_num}"
            )

            if "message" in data and self.storage.is_waiting_for_admin_password(chat_id) and text != "/cancel":
                self.command_handler.handle_admin_password(chat_id, text)
                return make_response("OK")

            # A stale button must never be interpreted as confirmation for another booking.
            is_button = text.startswith(PREFIX) or text == "PAYMENT_CONFIRMED"
            payment_confirmed = text.replace(" ", "") in ("결제완료", "결제했어요", "결제했습니다")
            if is_button or payment_confirmed:
                with self.storage.reservation_lock(chat_id, timeout=60, blocking_timeout=5):
                    response = self._confirm(chat_id, text, is_button, "callback_query" in data)
                if is_button and "callback_query" in data:
                    self.telegram.remove_payment_button(chat_id, message, text)
                return response
            payment_status = self.storage.get_payment_status(chat_id)
            single_active = payment_status and payment_status.reminder_active and not payment_status.completed
            multi_status = self.storage.get_multi_reservation_status(chat_id)
            multi_active = multi_status and multi_status.should_show_reminder()
            action = confirmation(chat_id, payment_status, multi_status, self.storage.get_current_seat_index(chat_id))
            cancel_words = ("cancel", "Cancel", "CANCEL", "취소", "CANCEL_RESERVATION")
            if (single_active or multi_active) and text and not text.startswith("/") and text not in cancel_words:
                if text.replace(" ", "") in ("결제취소", "결제중단"):
                    self.telegram.send_message(
                        chat_id, "결제 화면을 닫아도 예약이 남아 있을 수 있습니다. 예약 내역과 장바구니를 확인해 주세요. "
                        "봇은 예약을 취소하지 않으며 기존 알림은 유지됩니다.",
                        reply_markup={"inline_keyboard": link_rows(confirm_payment=action)},
                    )
                    return make_response("OK")
                return self._prompt_payment(chat_id, action)
            # Handle /cancel command first (works in any state)
            is_cancel_intent = (
                text == "/cancel" or text in cancel_words or
                (session and session.last_action == UserProgress.FINDING_TICKET and text in ("N", "n", "아니오", "작업 취소"))
            )
            if is_cancel_intent:
                self.command_handler.handle_cancel(chat_id)
                return make_response("OK")

            # Route commands BEFORE checking random seating state
            # This allows users to use /help, /status even during payment waiting
            if self.command_handler.is_command(text):
                self.command_handler.route_command(chat_id, text)
                return make_response("OK")

            # Check if random seating in progress (waiting for payment confirmation)
            current_seat = self.storage.get_current_seat_index(chat_id)
            if current_seat is not None:  # Random seating in progress
                return self._prompt_payment(chat_id, action)
            # Handle natural language reservation callback query
            if text.startswith("NL_"):
                if session and in_progress:
                    self.conversation_handler.handle_natural_callback(chat_id, text, session)
                else:
                    self.telegram.send_message(
                        chat_id,
                        "[진행중인 예약프로세스가 없습니다]\n/start 를 입력하여 작업을 시작하세요."
                    )
                return make_response("OK")

            # Handle conversation flow (non-command messages)
            if in_progress:
                # Handle conversation flow
                self.conversation_handler.handle_message(chat_id, text)
            else:
                # No active session and not a command
                self.telegram.send_message(
                    chat_id,
                    "[진행중인 예약프로세스가 없습니다]\n/start 를 입력하여 작업을 시작하세요."
                )

            return make_response("OK")

        except Exception as e:
            logger.error("webhook_failed error=%s", type(e).__name__)
            return make_response("OK")  # Still return OK to Telegram

    def _prompt_payment(self, chat_id, action):
        self.telegram.send_message(
            chat_id, "결제를 마친 경우에만 아래 [✅ 결제완료] 버튼을 눌러 주세요." if action else "공식 앱에서 발권 여부를 확인해 주세요.",
            reply_markup={"inline_keyboard": payment_rows(action) or link_rows()},
        )
        return make_response("OK")

    def _confirm(self, chat_id, text, is_button, from_callback):
        single = self.storage.get_payment_status(chat_id)
        multi = self.storage.get_multi_reservation_status(chat_id)
        seat = self.storage.get_current_seat_index(chat_id)
        action = confirmation(chat_id, single, multi, seat)
        if is_button and (not from_callback or text != action):
            self.telegram.send_message(chat_id, "이미 결제 완료 처리되었거나 만료된 버튼입니다. /status 를 확인해 주세요.")
        elif single and single.reminder_active and not single.completed and action:
            self.payment_reminder.confirm_payment(chat_id)
        elif seat is not None and action and self.multi_reminder.mark_seat_paid(chat_id, seat + 1):
            self.storage.mark_payment_ready(chat_id, seat)
            self.storage.set_current_seat_index(chat_id, None)
            self.telegram.send_message(chat_id, f"✅ {seat + 1}번째 좌석 사용자 결제 확인. 다음 좌석을 탐색합니다.")
        elif seat is None and action and self.multi_reminder.mark_all_paid(chat_id):
            self.storage.reset_retry_count(chat_id)
            self.storage.delete_last_search_params(chat_id)
            self.telegram.send_message(chat_id, "모든 좌석의 결제 알림을 중단했습니다. 좌석별 발권 내역을 확인해 주세요.",
                                       reply_markup={"inline_keyboard": link_rows()})
        else:
            self.telegram.send_message(chat_id, "확인 대기 중인 결제가 없습니다. 공식 발권 내역을 확인해 주세요.")
        return make_response("OK")
