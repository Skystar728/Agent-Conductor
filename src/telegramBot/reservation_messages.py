"""Telegram copy for individual and grouped reservations."""
from config.settings import settings
from models.deadlines import deadline_text, reservation_deadline


def partial_message(seat_index: int, total_seats: int, reservation) -> str:
    """Build message for partial reservation success."""
    extra_info = []
    if hasattr(reservation, 'rsv_id') and reservation.rsv_id:
        extra_info.append(f"🎫 예약번호: {reservation.rsv_id}")
    if hasattr(reservation, 'price') and reservation.price:
        extra_info.append(f"💰 결제금액: {reservation.price:,}원")
    extra_str = ("\n" + "\n".join(extra_info)) if extra_info else ""

    return f"""
🎉 {seat_index + 1}/{total_seats}번째 좌석 예약 성공!

━━━━━━━━━━━━━━━━━━━━
{reservation}{extra_str}
━━━━━━━━━━━━━━━━━━━━

⏰ {deadline_text(reservation_deadline(reservation))}

📱 [가장 빠른 방법] 스마트폰 공식 승차권 앱
   1. 스마트폰 앱 실행 (자동 로그인)
   2. 하단 [승차권 확인] 또는 [장바구니] 터치
   3. [결제하기] 진행

🌐 [웹 브라우저 결제]
   🔗 바로가기: {settings.TRAIN_PAYMENT_URL}

💡 결제 후 아래 [✅ 결제완료] 버튼을 눌러 주세요. 다음 좌석은 확인 후에만 탐색합니다.
"""


def final_message(all_reservations: list, total_seats: int) -> str:
    """Build final message for all random reservations complete."""
    reservation_details = "\n".join([
        f"좌석 {i+1}: {r.get('train_info', 'N/A')} · {r.get('deadline_text', '기한 확인 필요')}"
        for i, r in enumerate(all_reservations)
    ])

    return f"""
🎉🎉 모든 좌석 예약 완료! 🎉🎉

총 {total_seats}명의 좌석이 개별적으로 예약되었습니다.
(랜덤 배치: 좌석이 떨어져 있을 수 있습니다)

━━━━━━━━━━━━━━━━━━━━
{reservation_details}
━━━━━━━━━━━━━━━━━━━━

⚠️ 중요 안내:
• 코레일+에서 좌석별 결제 기한과 발권 내역을 확인해 주세요.

📱 [가장 빠른 방법] 스마트폰 공식 승차권 앱
   1. 스마트폰 앱 실행 ➡️ 하단 [승차권 확인/장바구니]
   2. 각 좌석 [결제하기] 진행

🌐 [웹 브라우저 결제]
   🔗 바로가기: {settings.TRAIN_PAYMENT_URL}

✅ 축하합니다! 🎊
"""
