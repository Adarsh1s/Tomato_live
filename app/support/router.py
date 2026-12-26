import json
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.security import require_roles
from app.config import settings
from app.db import get_db
from app.errors import AppError
from app.models import Order, OrderEvent, Restaurant, User
from app.rate_limit import rate_limit
from app.redis import RIDERS_GEO_KEY, get_redis
from app.support.delays import ALL_STATUSES, classify_delay_reason
from app.tracking.eta import compute_eta_minutes

support_router = APIRouter(prefix="/api/support", tags=["support"])
ops_router = APIRouter(prefix="/api/ops", tags=["ops"])


class SupportAskRequest(BaseModel):
    order_id: int
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: int
    status: str
    eta: int | None
    delay_reason: str
    answer: str


class DelayReportItem(BaseModel):
    order_id: int
    status: str
    promised_at: datetime | None
    delay_reason: str


def _template_answer(order_status: str, eta: int | None, delay_reason: str) -> str:
    eta_part = f" Estimated arrival in {eta} minute(s)." if eta is not None else ""
    if delay_reason == "NOT_LATE":
        return f"Your order is currently {order_status} and on track.{eta_part}"
    return (
        f"Your order is currently {order_status} "
        f"(delay reason: {delay_reason}).{eta_part}"
    )


def _mentions_wrong_status(answer: str, actual_status: str) -> bool:
    upper = answer.upper()
    for st in ALL_STATUSES:
        if st != actual_status and st in upper:
            return True
    return False


async def _call_llm_with_tools(
    order: Order,
    events: list[OrderEvent],
    eta: int | None,
    delay_reason: str,
    rider_pos: tuple[float, float] | None,
    question: str,
) -> str | None:
    if not settings.llm_api_key:
        return None

    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_order",
                "description": "Get current status, payment status, ETA, and delay reason for the order",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_order_timeline",
                "description": "Get chronological timeline events for the order",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_rider_location",
                "description": "Get current rider coordinates if assigned",
                "parameters": {"type": "object", "properties": {}},
            },
        },
    ]

    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are Tomato Live order support. Use the provided tools to inspect the order. "
                "Be concise and accurate. Never contradict the database status."
            ),
        },
        {"role": "user", "content": f"Order #{order.id}: {question}"},
    ]

    def run_tool(name: str) -> str:
        if name == "get_order":
            return json.dumps(
                {
                    "order_id": order.id,
                    "status": order.status,
                    "payment_status": order.payment_status,
                    "eta": eta,
                    "delay_reason": delay_reason,
                }
            )
        if name == "get_order_timeline":
            return json.dumps(
                [{"type": e.type, "actor": e.actor, "at": e.at.isoformat()} for e in events]
            )
        if name == "get_rider_location":
            if rider_pos is None:
                return json.dumps({"assigned": False})
            return json.dumps({"assigned": True, "lat": rider_pos[0], "lng": rider_pos[1]})
        return "{}"

    url = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"}

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for _ in range(3):
                resp = await client.post(
                    url,
                    headers=headers,
                    json={
                        "model": settings.llm_model,
                        "messages": messages,
                        "tools": tools,
                    },
                )
                resp.raise_for_status()
                choice = resp.json()["choices"][0]["message"]
                tool_calls = choice.get("tool_calls") or []
                if not tool_calls:
                    return choice.get("content")
                messages.append(choice)
                for tc in tool_calls:
                    fn_name = tc["function"]["name"]
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": run_tool(fn_name),
                        }
                    )
    except Exception:
        return None
    return None


@support_router.post(
    "/ask",
    response_model=SupportAskResponse,
    dependencies=[Depends(rate_limit("support", limit=20, window_seconds=60))],
)
async def ask_support(
    body: SupportAskRequest,
    user: User = Depends(require_roles("customer")),
    db: AsyncSession = Depends(get_db),
) -> SupportAskResponse:
    order = await db.scalar(select(Order).where(Order.id == body.order_id))
    if order is None:
        raise AppError(
            code="ORDER_NOT_FOUND",
            message="Order not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if order.customer_id != user.id:
        raise AppError(
            code="FORBIDDEN",
            message="You can only ask about your own orders",
            status_code=status.HTTP_403_FORBIDDEN,
        )

    events = (
        await db.scalars(
            select(OrderEvent).where(OrderEvent.order_id == order.id).order_by(OrderEvent.at.asc())
        )
    ).all()
    restaurant = await db.scalar(select(Restaurant).where(Restaurant.user_id == order.restaurant_id))

    rider_pos: tuple[float, float] | None = None
    if order.rider_id is not None:
        redis = get_redis()
        pos = await redis.geopos(RIDERS_GEO_KEY, str(order.rider_id))
        if pos and pos[0] is not None:
            rider_pos = (float(pos[0][1]), float(pos[0][0]))

    eta = None
    if restaurant is not None:
        eta = compute_eta_minutes(
            status=order.status,
            accepted_at=order.accepted_at,
            rest_lat=restaurant.lat,
            rest_lng=restaurant.lng,
            drop_lat=order.drop_lat,
            drop_lng=order.drop_lng,
            rider_pos=rider_pos,
        )

    delay_reason = classify_delay_reason(order, list(events))
    llm_answer = await _call_llm_with_tools(
        order=order,
        events=list(events),
        eta=eta,
        delay_reason=delay_reason,
        rider_pos=rider_pos,
        question=body.question,
    )

    if not llm_answer or _mentions_wrong_status(llm_answer, order.status):
        answer = _template_answer(order.status, eta, delay_reason)
    else:
        answer = llm_answer

    return SupportAskResponse(
        order_id=order.id,
        status=order.status,
        eta=eta,
        delay_reason=delay_reason,
        answer=answer,
    )


@ops_router.get("/delays", response_model=list[DelayReportItem])
async def get_ops_delays(
    _admin: User = Depends(require_roles("admin")),
    db: AsyncSession = Depends(get_db),
) -> list[DelayReportItem]:
    now = datetime.now(UTC)
    orders = (
        await db.scalars(
            select(Order)
            .where(Order.promised_at.is_not(None))
            .order_by(Order.id.desc())
            .limit(200)
        )
    ).all()

    report: list[DelayReportItem] = []
    for order in orders:
        events = (
            await db.scalars(
                select(OrderEvent)
                .where(OrderEvent.order_id == order.id)
                .order_by(OrderEvent.at.asc())
            )
        ).all()
        reason = classify_delay_reason(order, list(events), now=now)
        if reason != "NOT_LATE":
            report.append(
                DelayReportItem(
                    order_id=order.id,
                    status=order.status,
                    promised_at=order.promised_at,
                    delay_reason=reason,
                )
            )
    return report
