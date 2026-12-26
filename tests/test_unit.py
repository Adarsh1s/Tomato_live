import os
from datetime import UTC, datetime, timedelta

from app.models import Order, OrderEvent
from app.payments.router import _parse_signature_header
from app.support.delays import classify_delay_reason
from app.tracking.eta import compute_eta_minutes, haversine_km


def test_haversine_and_eta_stages():
    dist = haversine_km(12.9716, 77.5946, 12.9816, 77.6046)
    assert 1.0 < dist < 2.0

    now = datetime.now(UTC)
    eta_no_rider = compute_eta_minutes(
        status="ACCEPTED",
        accepted_at=now - timedelta(minutes=5),
        rest_lat=12.9716,
        rest_lng=77.5946,
        drop_lat=12.9916,
        drop_lng=77.6146,
        rider_pos=None,
        now=now,
    )
    assert eta_no_rider is not None and eta_no_rider >= 10

    eta_picked_up = compute_eta_minutes(
        status="PICKED_UP",
        accepted_at=now - timedelta(minutes=15),
        rest_lat=12.9716,
        rest_lng=77.5946,
        drop_lat=12.9916,
        drop_lng=77.6146,
        rider_pos=(12.9850, 77.6080),
        now=now,
    )
    assert eta_picked_up is not None and eta_picked_up < eta_no_rider

    assert (
        compute_eta_minutes(
            status="DELIVERED",
            accepted_at=now,
            rest_lat=12.97,
            rest_lng=77.59,
            drop_lat=12.98,
            drop_lng=77.60,
            now=now,
        )
        == 0
    )


def test_delay_classification_rules():
    now = datetime.now(UTC)
    unpaid = Order(
        id=1,
        customer_id=1,
        restaurant_id=2,
        items=[],
        total=100,
        status="PLACED",
        payment_status="UNPAID",
        drop_lat=12.97,
        drop_lng=77.59,
    )
    assert classify_delay_reason(unpaid, [], now=now) == "PAYMENT_PENDING"

    late_order = Order(
        id=2,
        customer_id=1,
        restaurant_id=2,
        items=[],
        total=100,
        status="READY",
        payment_status="PAID",
        drop_lat=12.97,
        drop_lng=77.59,
        promised_at=now - timedelta(minutes=5),
    )
    events = [
        OrderEvent(order_id=2, type="PAYMENT_PAID", actor="webhook", at=now - timedelta(minutes=30)),
        OrderEvent(order_id=2, type="STATUS_ACCEPTED", actor="restaurant:2", at=now - timedelta(minutes=29)),
        OrderEvent(order_id=2, type="STATUS_READY", actor="restaurant:2", at=now - timedelta(minutes=15)),
        OrderEvent(order_id=2, type="OFFER_EXPIRED", actor="sweeper", at=now - timedelta(minutes=10)),
    ]
    assert classify_delay_reason(late_order, events, now=now) == "OFFERS_TIMED_OUT"


def test_parse_signature_header():
    ts, v1 = _parse_signature_header("t=1700000000,v1=abcdef1234")
    assert ts == 1700000000
    assert v1 == "abcdef1234"
    assert os.environ.get("PYTEST_CURRENT_TEST") is not None
