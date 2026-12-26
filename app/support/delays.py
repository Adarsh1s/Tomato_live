from datetime import UTC, datetime

from app.models import Order, OrderEvent

ALL_STATUSES = ("PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED")


def classify_delay_reason(
    order: Order,
    events: list[OrderEvent],
    now: datetime | None = None,
) -> str:
    current = now or datetime.now(UTC)

    if order.payment_status != "PAID":
        return "PAYMENT_PENDING"

    if order.status == "CANCELLED":
        return "NOT_LATE"

    event_times: dict[str, list[datetime]] = {}
    for ev in events:
        event_times.setdefault(ev.type, []).append(ev.at)

    delivered_at = event_times.get("STATUS_DELIVERED", [None])[-1]
    check_time = delivered_at or current

    is_late = order.promised_at is not None and check_time > order.promised_at
    if not is_late:
        return "NOT_LATE"

    if "OFFER_EXPIRED" in event_times and "OFFER_ACCEPTED" not in event_times:
        return "OFFERS_TIMED_OUT"

    if (
        "STATUS_READY" in event_times
        and "OFFER_ACCEPTED" not in event_times
        and "OFFER_SENT" not in event_times
    ):
        return "NO_RIDER_AVAILABLE"

    paid_at = event_times.get("PAYMENT_PAID", [None])[0]
    accepted_at = event_times.get("STATUS_ACCEPTED", [None])[0] or order.accepted_at
    ready_at = event_times.get("STATUS_READY", [None])[0]

    if paid_at and accepted_at and (accepted_at - paid_at).total_seconds() > 300:
        return "RESTAURANT_SLOW_ACCEPT"

    if accepted_at and ready_at and (ready_at - accepted_at).total_seconds() > 1200:
        return "KITCHEN_SLOW"

    return "TRAVEL_SLOW"
