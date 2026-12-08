"""虚拟道具：导入、发码、核销（M3）。

三条不变式各有对应用例：不超发（序列号唯一）、不重发（发放记录主键）、
不双花（锁定读 + 状态迁移）。
"""

import uuid

import pytest
from sqlalchemy import func, select

from app.consumers.order_paid import IssueVirtualCodesHandler
from app.core.exceptions import ConflictError, NotFoundError
from app.models.virtual import (
    CodeStatus,
    VirtualCode,
    VirtualCodePool,
    VirtualDelivery,
)
from app.services.virtual import (
    InsufficientCodes,
    hash_code,
    import_codes,
    issue_for_order,
    redeem_code,
)


async def _seed_pool(factory, sku_id, count: int, prefix: str = "CODE") -> list[str]:
    codes = [f"{prefix}-{index:04d}" for index in range(count)]
    async with factory() as session:
        await import_codes(session, sku_id=sku_id, codes=codes, name="测试池")
        await session.commit()
    return codes


async def _codes(factory, sku_id) -> list[VirtualCode]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(VirtualCode)
                    .where(VirtualCode.sku_id == sku_id)
                    .order_by(VirtualCode.id)
                )
            ).all()
        )


class TestImport:
    async def test_import_creates_pool_and_hashes_codes(self, catalog, factory):
        sku_id, _ = catalog
        codes = [" A-1 ", "A-2", "A-1", ""]  # 含重复与空白

        async with factory() as session:
            result = await import_codes(
                session, sku_id=sku_id, codes=codes, name="限定"
            )
            await session.commit()

        assert result.read == 3  # 空行不计
        assert result.unique == 2
        assert result.inserted == 2

        async with factory() as session:
            pool = await session.get(VirtualCodePool, sku_id)
            rows = list(
                (
                    await session.scalars(
                        select(VirtualCode).where(VirtualCode.sku_id == sku_id)
                    )
                ).all()
            )
        assert pool is not None and pool.name == "限定"
        assert len(rows) == 2
        stored = {row.code_hash for row in rows}
        assert hash_code("A-1") in stored
        # 明文绝不出现在库里
        assert "A-1" not in stored
        assert all(len(value) == 64 for value in stored)

    async def test_reimport_reports_duplicates(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 3)
        async with factory() as session:
            result = await import_codes(
                session, sku_id=sku_id, codes=["CODE-0000", "CODE-0001"]
            )
            await session.commit()
        assert result.inserted == 0
        assert result.duplicates == 2


class TestIssue:
    async def test_issues_codes_and_records_delivery(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 10)
        user_id = uuid.uuid4()
        order_no = "20261208100000abcdef"

        async with factory() as session:
            issued = await issue_for_order(
                session,
                order_no=order_no,
                user_id=user_id,
                items=[(sku_id, 3)],
            )
            await session.commit()

        assert issued == [(sku_id, 3)]
        rows = await _codes(factory, sku_id)
        assigned = [row for row in rows if row.status is CodeStatus.ISSUED]
        assert len(assigned) == 3
        assert {row.order_no for row in assigned} == {order_no}
        assert {row.user_id for row in assigned} == {user_id}
        assert all(row.issued_at is not None for row in assigned)

        async with factory() as session:
            delivery = await session.get(VirtualDelivery, (order_no, sku_id))
        assert delivery is not None and delivery.qty == 3

    async def test_same_order_is_issued_only_once(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 10)
        user_id = uuid.uuid4()
        order_no = "20261208100000repeat"

        for _ in range(2):
            async with factory() as session:
                issued = await issue_for_order(
                    session,
                    order_no=order_no,
                    user_id=user_id,
                    items=[(sku_id, 4)],
                )
                await session.commit()
            if _ == 0:
                assert issued == [(sku_id, 4)]
            else:
                assert issued == [], "重投不应该再发一批"

        rows = await _codes(factory, sku_id)
        assert len([row for row in rows if row.status is CodeStatus.ISSUED]) == 4

    async def test_sku_without_pool_is_skipped(self, catalog, factory):
        sku_id, _ = catalog
        async with factory() as session:
            issued = await issue_for_order(
                session,
                order_no="20261208100000physical",
                user_id=uuid.uuid4(),
                items=[(sku_id, 2)],
            )
            await session.commit()
        assert issued == []

    async def test_exhausted_pool_raises_and_assigns_nothing(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 2)
        order_no = "20261208100000short"

        async with factory() as session:
            with pytest.raises(InsufficientCodes) as exc_info:
                await issue_for_order(
                    session,
                    order_no=order_no,
                    user_id=uuid.uuid4(),
                    items=[(sku_id, 3)],
                )
            await session.rollback()
        assert exc_info.value.wanted == 3
        assert exc_info.value.got == 2

        rows = await _codes(factory, sku_id)
        assert all(row.status is CodeStatus.UNUSED for row in rows)
        async with factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(VirtualDelivery)
                .where(VirtualDelivery.order_no == order_no)
            )
        assert count == 0

    async def test_codes_are_not_reused_across_orders(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 10)
        user_id = uuid.uuid4()

        for index in range(2):
            async with factory() as session:
                await issue_for_order(
                    session,
                    order_no=f"2026120810000{index}",
                    user_id=user_id,
                    items=[(sku_id, 5)],
                )
                await session.commit()

        rows = await _codes(factory, sku_id)
        issued = [row for row in rows if row.status is CodeStatus.ISSUED]
        assert len(issued) == 10
        assert len({row.code_hash for row in issued}) == 10
        assert {row.order_no for row in issued} == {
            "20261208100000",
            "20261208100001",
        }

    async def test_handler_issues_for_paid_event(self, catalog, factory):
        sku_id, _ = catalog
        await _seed_pool(factory, sku_id, 5)
        user_id = uuid.uuid4()
        order_no = "20261208100000handler"

        handler = IssueVirtualCodesHandler(factory)
        await handler.handle(
            {
                "event_id": str(uuid.uuid4()),
                "payload": {
                    "order_no": order_no,
                    "user_id": str(user_id),
                    "items": [{"sku_id": str(sku_id), "qty": 2, "price": "99.00"}],
                },
            }
        )

        rows = await _codes(factory, sku_id)
        assert len([row for row in rows if row.status is CodeStatus.ISSUED]) == 2


class TestRedeem:
    async def _issued_code(self, catalog, factory) -> tuple[str, uuid.UUID]:
        """发一个码，返回 (明文, 用户 id)。明文排序后取第一个。"""
        sku_id, _ = catalog
        codes = await _seed_pool(factory, sku_id, 3)
        user_id = uuid.uuid4()
        async with factory() as session:
            await issue_for_order(
                session,
                order_no="20261208100000redeem",
                user_id=user_id,
                items=[(sku_id, 1)],
            )
            await session.commit()
        # 发码按 id 升序取，id 与导入时 sorted(codes) 的顺序一致
        return sorted(codes)[0], user_id

    async def test_redeem_succeeds_once(self, catalog, factory):
        code, user_id = await self._issued_code(catalog, factory)

        async with factory() as session:
            row = await redeem_code(session, user_id=user_id, code=code)
            await session.commit()

        assert row.status is CodeStatus.REDEEMED
        assert row.redeemed_at is not None

    async def test_second_redeem_is_rejected(self, catalog, factory):
        code, user_id = await self._issued_code(catalog, factory)

        async with factory() as session:
            await redeem_code(session, user_id=user_id, code=code)
            await session.commit()

        async with factory() as session:
            with pytest.raises(ConflictError) as exc_info:
                await redeem_code(session, user_id=user_id, code=code)
            await session.rollback()

        assert exc_info.value.code == "CODE_ALREADY_REDEEMED"

    async def test_other_user_cannot_redeem(self, catalog, factory):
        code, _ = await self._issued_code(catalog, factory)

        async with factory() as session:
            with pytest.raises(NotFoundError) as exc_info:
                await redeem_code(session, user_id=uuid.uuid4(), code=code)
            await session.rollback()

        # 不区分「不存在」与「不是你的」，避免探测
        assert exc_info.value.code == "CODE_NOT_FOUND"

    async def test_unknown_code_is_404(self, catalog, factory):
        async with factory() as session:
            with pytest.raises(NotFoundError):
                await redeem_code(session, user_id=uuid.uuid4(), code="NOPE-0001")
            await session.rollback()
