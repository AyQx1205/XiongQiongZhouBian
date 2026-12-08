"""五分钟演示：一条完整的限量发售链路（需先启动服务）。

前置：
    cd backend
    ..\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8000
    python -m scripts.demo --base-url http://127.0.0.1:8000

脚本会在当前 `DATABASE_URL` 指向的库里造数据（盲盒 + 虚拟道具 + 用户），
然后按顺序演示：限购 → 幂等重试 → 支付 → 开盒 → outbox → relay →
发码 → 核销。消费步骤在本进程内模拟 consumer，生产由 consumer 容器执行。
"""

import argparse
import asyncio
import uuid
from decimal import Decimal

import aio_pika
import httpx
from aio_pika import ExchangeType
from sqlalchemy import text

from app.config import settings
from app.consumers.base import EventConsumer
from app.consumers.order_paid import IssueVirtualCodesHandler
from app.database import SessionLocal, engine
from app.models.product import Product, ProductKind, ProductStatus, Sku
from app.models.user import User
from app.services.auth import create_access_token, hash_password
from app.services.blindbox import Rarity, VariantSpec, configure_variants
from app.services.inventory import init_stock
from app.services.publisher import EXCHANGE_NAME, EventPublisher
from app.services.virtual import import_codes
from app.tasks.relay import relay_once

VIRTUAL_CODES = [f"DEMO-{index:04d}" for index in range(10)]


async def _seed() -> dict:
    async with SessionLocal() as session:
        user = User(
            email=f"demo-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password=hash_password("DemoPass1"),
            first_name="Demo",
            last_name="Buyer",
            is_active=True,
        )
        session.add(user)
        await session.flush()
        token = create_access_token(str(user.id))

        box_product = Product(
            name="演示 · 限量盲盒",
            category="demo",
            status=ProductStatus.ON_SALE,
            max_per_user=2,
        )
        session.add(box_product)
        await session.flush()
        box_sku = Sku(product_id=box_product.id, spec="整盒", price=Decimal("129.00"))
        session.add(box_sku)
        await session.flush()
        await init_stock(session, box_sku.id, 50)
        await configure_variants(
            session,
            product_id=box_product.id,
            specs=[
                VariantSpec("常规款", Rarity.COMMON, 30, 30),
                VariantSpec("稀有款", Rarity.RARE, 15, 15),
                VariantSpec("隐藏款", Rarity.HIDDEN, 5, 5),
            ],
        )

        virtual_product = Product(
            name="演示 · 限定皮肤",
            category="demo",
            status=ProductStatus.ON_SALE,
            kind=ProductKind.VIRTUAL,
        )
        session.add(virtual_product)
        await session.flush()
        virtual_sku = Sku(
            product_id=virtual_product.id, spec="兑换码", price=Decimal("68.00")
        )
        session.add(virtual_sku)
        await session.flush()
        await init_stock(session, virtual_sku.id, 50)
        await import_codes(
            session,
            sku_id=virtual_sku.id,
            codes=VIRTUAL_CODES,
            name="演示码池",
        )

        await session.commit()
        return {
            "token": token,
            "box_sku": str(box_sku.id),
            "virtual_sku": str(virtual_sku.id),
            "virtual_product": str(virtual_product.id),
        }


async def _order(client, base, token, sku_id, qty, key) -> httpx.Response:
    return await client.post(
        f"{base}/api/v1/orders",
        json={"items": [{"sku_id": sku_id, "qty": qty}]},
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": key,
        },
    )


async def main() -> int:
    parser = argparse.ArgumentParser(description="五分钟演示")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    data = await _seed()
    token = data["token"]
    print(f"[1/8] 数据就绪：盲盒 SKU={data['box_sku']} 虚拟 SKU={data['virtual_sku']}")

    key = uuid.uuid4().hex
    async with httpx.AsyncClient(timeout=30) as client:
        first = await _order(client, base, token, data["box_sku"], 1, key)
        print(f"[2/8] 下单盲盒：{first.status_code} {first.json().get('state')}")
        replay = await _order(client, base, token, data["box_sku"], 1, key)
        print(
            f"[3/8] 同 Idempotency-Key 重试：{replay.status_code} "
            f"同一单={replay.json()['order_no'] == first.json()['order_no']}"
        )

        second = await _order(client, base, token, data["box_sku"], 1, uuid.uuid4().hex)
        third = await _order(client, base, token, data["box_sku"], 1, uuid.uuid4().hex)
        print(
            f"[4/8] 限购 2 件：第 2 单 {second.status_code}，"
            f"第 3 单 {third.status_code} {third.json()['error']['code']}"
        )

        box_order = first.json()["order_no"]
        paid = await client.post(
            f"{base}/api/v1/orders/{box_order}/pay",
            headers={"Authorization": f"Bearer {token}"},
        )
        box = await client.get(
            f"{base}/api/v1/orders/{box_order}/box",
            headers={"Authorization": f"Bearer {token}"},
        )
        payload = box.json()
        print(
            f"[5/8] 支付 {paid.status_code} → 开盒 revealed={payload['revealed']} "
            f"抽到={[draw['variant_name'] for draw in payload['draws']]}"
        )

        virtual = await _order(
            client, base, token, data["virtual_sku"], 2, uuid.uuid4().hex
        )
        virtual_no = virtual.json()["order_no"]
        await client.post(
            f"{base}/api/v1/orders/{virtual_no}/pay",
            headers={"Authorization": f"Bearer {token}"},
        )
        async with SessionLocal() as session:
            pending = await session.scalar(
                text(
                    "SELECT COUNT(*) FROM outbox "
                    "WHERE status='PENDING' AND aggregate_id=:no"
                ),
                {"no": virtual_no},
            )
        print(f"[6/8] 支付虚拟道具 → outbox 待投递 = {pending}")

        queue_name = f"demo.order.paid.{uuid.uuid4().hex[:8]}"
        connection = await aio_pika.connect_robust(settings.rabbitmq_url)
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            EXCHANGE_NAME, ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(queue_name, auto_delete=True)
        await queue.bind(exchange, routing_key="order.paid")

        publisher = EventPublisher(settings.rabbitmq_url)
        await publisher.connect()
        try:
            stats = await relay_once(SessionLocal, publisher)
        finally:
            await publisher.close()
        print(f"[7/8] relay 投递：{stats.as_dict()}")

        consumer = EventConsumer(
            session_factory=SessionLocal,
            handler=IssueVirtualCodesHandler(SessionLocal),
            queue_name="q.demo.order.paid",
            routing_keys=["order.paid"],
        )
        handled = 0
        while True:
            message = await queue.get(no_ack=False, fail=False, timeout=1)
            if message is None:
                break
            await consumer.handle_message(message)
            handled += 1
        async with SessionLocal() as session:
            issued = await session.scalar(
                text(
                    "SELECT COUNT(*) FROM virtual_codes "
                    "WHERE status='ISSUED' AND order_no=:no"
                ),
                {"no": virtual_no},
            )
        print(f"[8/8] 消费 {handled} 条消息 → 发码 {issued} 个")

        code = sorted(VIRTUAL_CODES)[0]
        redeem = await client.post(
            f"{base}/api/v1/codes/redeem",
            json={"code": code},
            headers={"Authorization": f"Bearer {token}"},
        )
        again = await client.post(
            f"{base}/api/v1/codes/redeem",
            json={"code": code},
            headers={"Authorization": f"Bearer {token}"},
        )
        print(
            f"      核销：首次 {redeem.status_code}，重复 "
            f"{again.status_code} {again.json()['error']['code']}"
        )

        await channel.queue_delete(queue_name)
        await connection.close()

    await engine.dispose()
    print("\n演示完成：限购、幂等、支付、开盒、outbox、发码、核销全部走通。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
