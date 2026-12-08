"""事件信封的单元测试（不依赖 DB / broker）。

契约只有三条：event_id 唯一、occurred_at 由调用方传入（DB 时钟）、
序列化结果只含 JSON 原生类型。前两条错了，消费者就无法去重或对时。
"""

from datetime import datetime
from decimal import Decimal

from app.core.events import Event, EventType


def _event(**overrides) -> Event:
    values = {
        "aggregate_type": "order",
        "aggregate_id": "20261208100000abcdef",
        "payload": {"order_no": "x", "amount": "99.00"},
        "occurred_at": datetime(2026, 12, 8, 10, 0, 0),
    }
    values.update(overrides)
    return Event.create(EventType.ORDER_PAID, **values)


def test_create_sets_envelope_fields() -> None:
    occurred_at = datetime(2026, 12, 8, 10, 0, 0)
    event = _event(occurred_at=occurred_at)

    assert event.event_type == "order.paid"
    assert event.event_version == 1
    assert event.aggregate_type == "order"
    assert event.aggregate_id == "20261208100000abcdef"
    assert len(event.event_id) == 36  # uuid4 字符串
    assert event.occurred_at == occurred_at


def test_event_ids_are_unique() -> None:
    ids = {_event().event_id for _ in range(100)}
    assert len(ids) == 100


def test_to_body_is_json_ready_and_keeps_aggregate_shape() -> None:
    event = _event(occurred_at=datetime(2026, 12, 8, 10, 0, 0))

    body = event.to_body()

    assert body["type"] == "order.paid"
    assert body["version"] == 1
    assert body["occurred_at"] == "2026-12-08T10:00:00"
    assert body["aggregate"] == {"type": "order", "id": "20261208100000abcdef"}
    assert body["payload"]["amount"] == "99.00"
    # 只含 JSON 原生类型：datetime/Decimal 都必须提前转成字符串
    import json

    json.dumps(body)


def test_decimal_payload_must_be_stringified_by_caller() -> None:
    """Decimal 不是 JSON 原生类型——事件构造方必须先转字符串。

    这条测试是提醒：payload 由调用方组装，别把 ORM 的 Decimal 直接塞进来。
    """
    event = _event(payload={"amount": str(Decimal("99.00"))})
    assert event.to_body()["payload"]["amount"] == "99.00"


def test_routing_key_is_event_type() -> None:
    event = _event()
    assert event.routing_key == "order.paid"
