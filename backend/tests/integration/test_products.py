"""T04 验收：商品 / SKU 的增查改与分页。

依赖真实 MySQL（见 conftest）。不 mock 仓储——mock 掉 DB 就只能证明
「代码调了自己」，证明不了 SQL 能跑。

写接口需要管理员（M2 的 RBAC），所以创建/修改都带 `admin_headers`。
"""

import uuid

from httpx import AsyncClient


async def _create_product(client: AsyncClient, headers, **overrides) -> dict:
    payload = {
        "name": "星穹周边 · 景元手办",
        "description": "1/7 比例，附专用底座",
        "category": "figure",
        "skus": [
            {"spec": "默认", "price": "299.00"},
            {"spec": "限定版", "price": "499.00"},
        ],
    }
    payload.update(overrides)
    response = await client.post("/api/v1/products", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


class TestCreateProduct:
    async def test_create_with_skus(self, client: AsyncClient, admin_headers):
        body = await _create_product(client, admin_headers)

        assert body["name"] == "星穹周边 · 景元手办"
        assert body["status"] == "ON_SALE"
        assert len(body["skus"]) == 2
        # 金额以字符串返回：JSON number 是 IEEE754，金额不能用浮点承载
        assert {sku["price"] for sku in body["skus"]} == {"299.00", "499.00"}
        assert all(sku["id"] for sku in body["skus"])

    async def test_create_without_skus_is_allowed(
        self, client: AsyncClient, admin_headers
    ):
        """先建 SPU、后补 SKU 也是合法流程（`/products/{id}/skus`）。"""
        body = await _create_product(client, admin_headers, skus=[])
        assert body["skus"] == []

    async def test_negative_price_is_rejected(self, client: AsyncClient, admin_headers):
        response = await client.post(
            "/api/v1/products",
            json={"name": "x", "skus": [{"spec": "a", "price": "-1.00"}]},
            headers=admin_headers,
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


class TestAddSku:
    async def test_add_sku_to_existing_product(
        self, client: AsyncClient, admin_headers
    ):
        product = await _create_product(client, admin_headers, skus=[])

        response = await client.post(
            f"/api/v1/products/{product['id']}/skus",
            json={"spec": "追加色", "price": "129.50"},
            headers=admin_headers,
        )

        assert response.status_code == 201
        assert response.json()["price"] == "129.50"

        detail = await client.get(f"/api/v1/products/{product['id']}")
        assert len(detail.json()["skus"]) == 1


class TestGetProduct:
    async def test_get_existing(self, client: AsyncClient, admin_headers):
        product = await _create_product(client, admin_headers)
        response = await client.get(f"/api/v1/products/{product['id']}")

        assert response.status_code == 200
        assert response.json()["id"] == product["id"]

    async def test_get_missing_returns_404(self, client: AsyncClient):
        response = await client.get(f"/api/v1/products/{uuid.uuid4()}")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"

    async def test_malformed_uuid_returns_422(self, client: AsyncClient):
        response = await client.get("/api/v1/products/not-a-uuid")
        assert response.status_code == 422


class TestPagination:
    async def test_pages_do_not_overlap(self, client: AsyncClient, admin_headers):
        for index in range(25):
            await _create_product(
                client, admin_headers, name=f"商品-{index:02d}", skus=[]
            )

        seen: list[str] = []
        for page in (1, 2, 3):
            response = await client.get(
                "/api/v1/products", params={"page": page, "size": 10}
            )
            assert response.status_code == 200
            body = response.json()
            assert body["meta"] == {"total": 25, "page": page, "size": 10}
            seen.extend(item["id"] for item in body["items"])

        assert len(seen) == 25
        assert len(set(seen)) == 25, "翻页出现重复记录，排序不稳定"

    async def test_size_out_of_range_is_rejected(self, client: AsyncClient):
        response = await client.get("/api/v1/products", params={"size": 1000})
        assert response.status_code == 422


class TestFilterAndStatus:
    async def test_filter_by_category(self, client: AsyncClient, admin_headers):
        await _create_product(
            client, admin_headers, name="A", category="figure", skus=[]
        )
        await _create_product(
            client, admin_headers, name="B", category="badge", skus=[]
        )

        response = await client.get("/api/v1/products", params={"category": "badge"})
        body = response.json()

        assert body["meta"]["total"] == 1
        assert body["items"][0]["name"] == "B"

    async def test_off_sale_is_visible_in_detail_but_filterable(
        self, client: AsyncClient, admin_headers
    ):
        product = await _create_product(client, admin_headers)

        patched = await client.patch(
            f"/api/v1/products/{product['id']}",
            json={"status": "OFF_SALE"},
            headers=admin_headers,
        )
        assert patched.status_code == 200
        assert patched.json()["status"] == "OFF_SALE"

        # 详情仍然可查（管理端要看），但列表可以按状态筛掉
        assert (
            await client.get(f"/api/v1/products/{product['id']}")
        ).status_code == 200

        listed = await client.get("/api/v1/products", params={"status": "OFF_SALE"})
        assert listed.json()["meta"]["total"] == 1

    async def test_update_is_partial(self, client: AsyncClient, admin_headers):
        product = await _create_product(client, admin_headers)

        patched = await client.patch(
            f"/api/v1/products/{product['id']}",
            json={"name": "改名后"},
            headers=admin_headers,
        )
        body = patched.json()

        assert body["name"] == "改名后"
        # 未传的字段不能被清空
        assert body["category"] == "figure"
        assert body["description"] == "1/7 比例，附专用底座"
        assert len(body["skus"]) == 2
