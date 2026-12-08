"""盲盒：概率公示、抽盒、揭示、守恒（M5）。

覆盖「确定性随机、支付后可见、售罄重抽、两层库存守恒」四件事。
"""

from sqlalchemy import func, select, text

from app.models.blindbox import BoxDraw, BoxVariant, Rarity
from app.models.inventory import Inventory
from app.services.blindbox import (
    VariantSpec,
    configure_variants,
    draw_candidates,
    draw_seed,
)
from tests.integration.helpers import auth, body, create_order, pay, pay_headers


async def _configure(factory, product_id, specs) -> None:
    async with factory() as session:
        await configure_variants(
            session,
            product_id=product_id,
            specs=[VariantSpec(*spec) for spec in specs],
        )
        await session.commit()


async def _variants(factory, product_id) -> list[BoxVariant]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(BoxVariant)
                    .where(BoxVariant.product_id == product_id)
                    .order_by(BoxVariant.id)
                )
            ).all()
        )


async def _draws(factory, order_no) -> list[BoxDraw]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(BoxDraw)
                    .where(BoxDraw.order_no == order_no)
                    .order_by(BoxDraw.seq)
                )
            ).all()
        )


DEFAULT_SPECS = [
    ("常规款", Rarity.COMMON, 70, 70),
    ("稀有款", Rarity.RARE, 25, 25),
    ("隐藏款", Rarity.HIDDEN, 5, 5),
]


class TestOdds:
    async def test_odds_are_published_with_version(self, api, catalog, factory):
        _, product_id = catalog
        await _configure(factory, product_id, DEFAULT_SPECS)

        response = await api.get(f"/api/v1/products/{product_id}/odds")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["odds_version"] == 2  # 配置一次 +1
        probabilities = {row["name"]: row["probability"] for row in data["variants"]}
        assert probabilities == {
            "常规款": 0.7,
            "稀有款": 0.25,
            "隐藏款": 0.05,
        }

    async def test_non_blindbox_has_no_odds(self, api, catalog):
        _, product_id = catalog
        response = await api.get(f"/api/v1/products/{product_id}/odds")
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "NOT_A_BLIND_BOX"


class TestDraw:
    async def test_order_draws_and_hides_until_paid(
        self, api, catalog, buyers, factory
    ):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _configure(factory, product_id, DEFAULT_SPECS)

        created = await api.post(
            "/api/v1/orders", json=body(sku_id, 2), headers=pay_headers(token)
        )
        assert created.status_code == 201, created.text
        order_no = created.json()["order_no"]
        # 订单响应里不能出现款式信息
        assert "variant" not in created.text

        draws = await _draws(factory, order_no)
        assert [draw.seq for draw in draws] == [0, 1]
        assert len({draw.seed for draw in draws}) == 2
        assert all(draw.odds_version == 2 for draw in draws)
        assert all(draw.odds_snapshot for draw in draws)

        reveal = await api.get(f"/api/v1/orders/{order_no}/box", headers=auth(token))
        assert reveal.status_code == 200
        assert reveal.json()["revealed"] is False
        assert reveal.json()["draws"] == []
        assert reveal.json()["message"] == "支付后开盒"

    async def test_reveal_after_payment(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        _, token = buyers[0]
        await _configure(factory, product_id, DEFAULT_SPECS)

        order_no = await create_order(api, sku_id, token, 3)
        assert (await pay(api, order_no, token)).status_code == 200

        reveal = await api.get(f"/api/v1/orders/{order_no}/box", headers=auth(token))
        assert reveal.status_code == 200, reveal.text
        body_json = reveal.json()
        assert body_json["revealed"] is True
        assert len(body_json["draws"]) == 3
        assert {draw["variant_name"] for draw in body_json["draws"]} <= {
            "常规款",
            "稀有款",
            "隐藏款",
        }
        # 重复查询结果一致（结果已落库，不是每次重抽）
        again = await api.get(f"/api/v1/orders/{order_no}/box", headers=auth(token))
        assert again.json()["draws"] == body_json["draws"]

    async def test_draw_is_deterministic_from_seed(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        _, token = buyers[0]
        await _configure(factory, product_id, DEFAULT_SPECS)

        order_no = await create_order(api, sku_id, token, 2)
        variants = await _variants(factory, product_id)
        draws = await _draws(factory, order_no)

        for draw in draws:
            assert draw.seed == draw_seed(order_no, sku_id, draw.seq)
            first = next(draw_candidates(variants, draw.seed))
            if draw.fallback_attempts == 0:
                assert first.id == draw.variant_id

    async def test_sold_out_variant_is_redrawn(self, api, catalog, buyers, factory):
        """常规款权重 100 但已售罄：所有订单都必须落在剩余款上。"""
        sku_id, product_id = catalog
        _, token = buyers[0]
        await _configure(
            factory,
            product_id,
            [("常规款", Rarity.COMMON, 100, 1), ("兜底款", Rarity.COMMON, 1, 99)],
        )
        async with factory() as session:
            await session.execute(
                text(
                    "UPDATE box_variants SET available = 0 "
                    "WHERE product_id = :pid AND name = '常规款'"
                ),
                {"pid": product_id.hex},
            )
            await session.commit()

        for _ in range(10):
            order_no = await create_order(api, sku_id, token, 1)
            draws = await _draws(factory, order_no)
            variants = {
                variant.id: variant for variant in await _variants(factory, product_id)
            }
            assert all(variants[draw.variant_id].name == "兜底款" for draw in draws), (
                "售罄款不应该被抽中"
            )

    async def test_all_sold_out_rejects_without_draws(
        self, api, catalog, buyers, factory
    ):
        sku_id, product_id = catalog
        user_id, token = buyers[0]
        await _configure(
            factory,
            product_id,
            [("款A", Rarity.COMMON, 1, 1), ("款B", Rarity.COMMON, 1, 1)],
        )
        async with factory() as session:
            await session.execute(
                text("UPDATE box_variants SET available = 0 WHERE product_id = :pid"),
                {"pid": product_id.hex},
            )
            await session.commit()

        response = await api.post(
            "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
        )
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "OUT_OF_STOCK"

        async with factory() as session:
            draw_count = await session.scalar(select(func.count()).select_from(BoxDraw))
            inventory = await session.get(Inventory, sku_id)
        assert draw_count == 0
        assert inventory.available == 100

    async def test_cancel_returns_variant_stock(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        _, token = buyers[0]
        await _configure(factory, product_id, DEFAULT_SPECS)

        order_no = await create_order(api, sku_id, token, 2)
        before = sum(
            variant.available for variant in await _variants(factory, product_id)
        )
        assert before == 98

        cancel = await api.post(
            f"/api/v1/orders/{order_no}/cancel", headers=auth(token)
        )
        assert cancel.status_code == 200

        after = sum(
            variant.available for variant in await _variants(factory, product_id)
        )
        assert after == 100
        draws = await _draws(factory, order_no)
        assert all(draw.released_at is not None for draw in draws)
        # 记录保留（审计），但已标记释放
        assert len(draws) == 2

    async def test_two_layer_stock_conservation(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        _, token = buyers[0]
        await _configure(factory, product_id, DEFAULT_SPECS)

        for _ in range(3):
            await create_order(api, sku_id, token, 2)

        async with factory() as session:
            inventory = await session.get(Inventory, sku_id)
        variant_available = sum(
            variant.available for variant in await _variants(factory, product_id)
        )
        assert inventory.available == 94
        assert variant_available == inventory.available

    async def test_reveal_requires_ownership(self, api, catalog, buyers, factory):
        sku_id, product_id = catalog
        _, owner_token = buyers[0]
        _, other_token = buyers[1]
        await _configure(factory, product_id, DEFAULT_SPECS)
        order_no = await create_order(api, sku_id, owner_token, 1)

        response = await api.get(
            f"/api/v1/orders/{order_no}/box", headers=auth(other_token)
        )
        assert response.status_code == 404
