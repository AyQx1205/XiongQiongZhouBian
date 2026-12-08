"""RBAC（M2）：商品写接口需要管理员，用户详情只能看自己。

最小实现：`users.role` 两档 + `require_admin` 依赖。管理员通过
`scripts/grant_admin.py` 授予，没有自助升级入口。
"""

import pytest_asyncio
from sqlalchemy import text

from tests.integration.helpers import auth

PRODUCT = {"name": "rbac-商品", "skus": []}


@pytest_asyncio.fixture(autouse=True)
async def _clean_products(factory):
    """这些用例通过 API 提交商品，语料以 rbac- 开头，单独收尾。"""
    yield
    async with factory() as session:
        await session.execute(text("DELETE FROM products WHERE name LIKE 'rbac-%'"))
        await session.commit()


class TestProductWritePermissions:
    async def test_anonymous_cannot_create(self, api):
        response = await api.post("/api/v1/products", json=PRODUCT)
        assert response.status_code == 401

    async def test_normal_user_cannot_create(self, api, buyers):
        _, token = buyers[0]
        response = await api.post("/api/v1/products", json=PRODUCT, headers=auth(token))
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "ADMIN_REQUIRED"

    async def test_admin_can_create(self, api, admin):
        _, token = admin
        response = await api.post("/api/v1/products", json=PRODUCT, headers=auth(token))
        assert response.status_code == 201, response.text
        assert response.json()["name"] == "rbac-商品"

    async def test_normal_user_cannot_patch_or_add_sku(self, api, admin, buyers):
        _, admin_token = admin
        created = await api.post(
            "/api/v1/products", json=PRODUCT, headers=auth(admin_token)
        )
        assert created.status_code == 201
        product_id = created.json()["id"]
        _, user_token = buyers[0]

        patched = await api.patch(
            f"/api/v1/products/{product_id}",
            json={"name": "rbac-改名"},
            headers=auth(user_token),
        )
        assert patched.status_code == 403

        added = await api.post(
            f"/api/v1/products/{product_id}/skus",
            json={"spec": "追加", "price": "1.00"},
            headers=auth(user_token),
        )
        assert added.status_code == 403

        # 管理员可以
        ok = await api.post(
            f"/api/v1/products/{product_id}/skus",
            json={"spec": "追加", "price": "1.00"},
            headers=auth(admin_token),
        )
        assert ok.status_code == 201


class TestUserReadPermissions:
    async def test_self_readable_others_404_admin_readable(self, api, buyers, admin):
        (owner_id, owner_token), (_, other_token) = buyers

        own = await api.get(f"/api/v1/users/{owner_id}", headers=auth(owner_token))
        assert own.status_code == 200

        stranger = await api.get(f"/api/v1/users/{owner_id}", headers=auth(other_token))
        assert stranger.status_code == 404, "403 会暴露用户 id 是否存在"

        _, admin_token = admin
        as_admin = await api.get(f"/api/v1/users/{owner_id}", headers=auth(admin_token))
        assert as_admin.status_code == 200

    async def test_anonymous_is_401(self, api, buyers):
        owner_id, _ = buyers[0]
        response = await api.get(f"/api/v1/users/{owner_id}")
        assert response.status_code == 401
