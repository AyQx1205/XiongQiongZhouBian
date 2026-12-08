"""兑换码核销接口（M3）。

覆盖：成功核销、重复核销 409、越权 404、未知码 404、未登录 401、限流 429。
"""

import uuid

from app.config import settings
from app.services.virtual import import_codes, issue_for_order
from tests.integration.helpers import auth

BASE = "/api/v1/codes/redeem"


async def _issued_code(factory, sku_id, user_id) -> str:
    codes = [f"R-{uuid.uuid4().hex[:8]}-{index}" for index in range(3)]
    async with factory() as session:
        await import_codes(session, sku_id=sku_id, codes=codes, name="接口测试")
        await issue_for_order(
            session,
            order_no=uuid.uuid4().hex[:24],
            user_id=user_id,
            items=[(sku_id, 1)],
        )
        await session.commit()
    return sorted(codes)[0]


class TestRedeem:
    async def test_redeem_success(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        user_id, token = buyers[0]
        code = await _issued_code(factory, sku_id, user_id)

        response = await api.post(BASE, json={"code": code}, headers=auth(token))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["sku_id"] == str(sku_id)
        assert body["redeemed_at"]
        assert body["message"] == "兑换成功"

    async def test_second_redeem_returns_409(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        user_id, token = buyers[0]
        code = await _issued_code(factory, sku_id, user_id)

        assert (
            await api.post(BASE, json={"code": code}, headers=auth(token))
        ).status_code == 200
        second = await api.post(BASE, json={"code": code}, headers=auth(token))

        assert second.status_code == 409, second.text
        assert second.json()["error"]["code"] == "CODE_ALREADY_REDEEMED"

    async def test_other_users_code_is_404(self, api, catalog, buyers, factory):
        sku_id, _ = catalog
        owner_id, _ = buyers[0]
        _, other_token = buyers[1]
        code = await _issued_code(factory, sku_id, owner_id)

        response = await api.post(BASE, json={"code": code}, headers=auth(other_token))

        assert response.status_code == 404, response.text
        assert response.json()["error"]["code"] == "CODE_NOT_FOUND"

    async def test_unknown_code_is_404(self, api, buyers):
        _, token = buyers[0]
        response = await api.post(
            BASE, json={"code": "R-NOPE-0001"}, headers=auth(token)
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "CODE_NOT_FOUND"

    async def test_requires_authentication(self, api):
        response = await api.post(BASE, json={"code": "R-ANY-0001"})
        assert response.status_code == 401

    async def test_short_code_is_422(self, api, buyers):
        _, token = buyers[0]
        response = await api.post(BASE, json={"code": "abc"}, headers=auth(token))
        assert response.status_code == 422

    async def test_rate_limit_returns_429(self, api, buyers, monkeypatch, redis_client):
        """超过限制的尝试在触达数据库之前被拒。

        限流键按用户隔离，因此不同用例之间不会互相污染（Redis 测试库每个
        用例开头会 FLUSHDB）。
        """
        monkeypatch.setattr(settings, "redeem_rate_limit", 2)
        _, token = buyers[0]

        first = await api.post(BASE, json={"code": "R-NOPE-0001"}, headers=auth(token))
        second = await api.post(BASE, json={"code": "R-NOPE-0002"}, headers=auth(token))
        third = await api.post(BASE, json={"code": "R-NOPE-0003"}, headers=auth(token))

        assert first.status_code == 404
        assert second.status_code == 404
        assert third.status_code == 429, third.text
        assert third.json()["error"]["code"] == "RATE_LIMITED"


class TestRateLimiter:
    async def test_counts_within_window(self, redis_client):
        from app.core.ratelimit import RateLimiter

        limiter = RateLimiter(redis_client, scope="test", limit=2, window_seconds=60)
        assert await limiter.hit("u1") is True
        assert await limiter.hit("u1") is True
        assert await limiter.hit("u1") is False
        # 不同 subject 互不影响
        assert await limiter.hit("u2") is True
