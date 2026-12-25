import hashlib
import hmac
import json
import time

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_db
from app.errors import AppError
from app.models import Order, OrderEvent, WebhookEvent

router = APIRouter(prefix="/api/payments", tags=["payments"])


def _parse_signature_header(header_value: str) -> tuple[int, str]:
    parts: dict[str, str] = {}
    for item in header_value.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k.strip()] = v.strip()
    if "t" not in parts or "v1" not in parts:
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Signature header must contain t and v1",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        ts = int(parts["t"])
    except ValueError as exc:
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Invalid timestamp in signature header",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc
    return ts, parts["v1"]


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict[str, object]:
    raw_body = await request.body()
    sig_header = (
        request.headers.get("X-Webhook-Signature")
        or request.headers.get("Stripe-Signature")
        or request.headers.get("X-Signature")
    )
    if not sig_header:
        raise AppError(
            code="MISSING_SIGNATURE",
            message="Missing webhook signature header",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    ts, v1 = _parse_signature_header(sig_header)
    if abs(time.time() - ts) > 300:
        raise AppError(
            code="STALE_WEBHOOK",
            message="Webhook timestamp is too old",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    signed_payload = f"{ts}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(
        settings.webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, v1):
        raise AppError(
            code="INVALID_SIGNATURE",
            message="Invalid webhook signature",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AppError(
            code="INVALID_JSON",
            message="Invalid JSON payload",
            status_code=status.HTTP_400_BAD_REQUEST,
        ) from exc

    event_id = payload.get("event_id") or payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    order_id = data.get("order_id")
    amount = data.get("amount")

    if not event_id or order_id is None or amount is None:
        raise AppError(
            code="VALIDATION_ERROR",
            message="Webhook payload requires id/event_id, order_id, and amount",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    inserted = await db.scalar(
        pg_insert(WebhookEvent)
        .values(event_id=str(event_id))
        .on_conflict_do_nothing(index_elements=["event_id"])
        .returning(WebhookEvent.event_id)
    )
    if inserted is None:
        await db.rollback()
        return {"received": True, "duplicate": True}

    if event_type is not None and event_type != "payment.succeeded":
        await db.commit()
        return {"received": True, "duplicate": False, "ignored": True}

    order = await db.scalar(select(Order).where(Order.id == int(order_id)).with_for_update())
    if order is None:
        await db.rollback()
        raise AppError(
            code="ORDER_NOT_FOUND",
            message="Order not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if int(amount) != order.total:
        await db.rollback()
        raise AppError(
            code="AMOUNT_MISMATCH",
            message="Payment amount does not match order total",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        )

    order.payment_status = "PAID"
    db.add(OrderEvent(order_id=order.id, type="PAYMENT_PAID", actor="webhook"))
    await db.commit()
    return {"received": True, "duplicate": False, "order_id": order.id}
