"""监控指标（T14）。

三条硬要求，每条都有对应用例：

1. **可抓取**：`/metrics` 返回 200 且业务指标真的会出现——一个「能打开但
   什么指标都没有」的端点，等于没做监控。
2. **`path` 标签是路由模板**：这是防 Prometheus 被 UUID 打爆的关键。
   写上原始 URL 的话，一条订单一个时间序列，压测十分钟就能把 TSDB 撑爆。
3. **埋点不改变业务结果**：拦截、失败、降级都要归到正确的标签上，而且
   采集器在表不存在时不能去打注定失败的 SQL。

所有断言都用**前后差值**：指标是进程级全局量，用例之间共享同一个注册表，
断言绝对值会在执行顺序变化时随机失败。
"""

from app.config import settings
from app.core import metrics as m
from app.services.inventory import init_stock
from app.services.projection import stock_key
from tests.integration.helpers import auth, body, create_order, pay_headers


def value(name: str, **labels) -> float:
    """读指标样本。未创建过的 label 组合返回 0（而不是 None）。"""
    return m.sample(name, **labels) or 0.0


# ── 可抓取性 ──────────────────────────────────────────────────────────────


async def test_metrics_endpoint_is_scrapeable(api):
    """抓 200、内容类型对、HTTP 层的三个指标都在。"""
    await api.get("/health")
    response = await api.get("/metrics")

    assert response.status_code == 200, response.text
    # Prometheus 按 content-type 选解析器，必须是 `text/plain` 家族。
    # 版本号不断言死：prometheus_client 0.26 把 CONTENT_TYPE_LATEST 从
    # `version=0.0.4` 改成了 `version=1.0.0`（文本格式 1.0.0 与 0.0.4 解析
    # 兼容，Prometheus 3.x 也认），写死会在下次升级时误报。
    assert response.headers["content-type"].startswith("text/plain")

    text_body = response.text
    # label 按字母序输出，断言时顺序必须一致
    assert 'http_requests_total{method="GET",path="/health",status="200"}' in text_body
    assert "http_request_duration_seconds_bucket" in text_body
    assert "http_requests_in_progress" in text_body
    # 连接池指标（M6）：抓取时同步一次，用来解释「P99 高但 CPU 低」
    assert "db_pool_size" in text_body
    assert "db_pool_checked_out" in text_body


async def test_duration_histogram_has_200ms_bucket(api):
    """20ms/200ms 两个桶必须存在。

    T15 的验收线是 P99 < 200ms。少了 0.2 这个桶，`histogram_quantile` 只能在
    0.5 和 1.0 之间插值，算出来的分位数没法用来判「达标还是没达标」。
    """
    await api.get("/health")
    text_body = (await api.get("/metrics")).text
    assert 'le="0.2"' in text_body
    assert 'le="0.025"' in text_body


async def test_metrics_endpoint_not_self_counted(api):
    """抓取自身不计入 `http_requests_total`。

    否则抓取频率会成为「最大流量来源」：Prometheus 每 5s 抓一次，面板上
    会看到一条恒定的基线，把真实 QPS 的相对变化盖住。
    """
    for _ in range(3):
        await api.get("/metrics")

    text_body = (await api.get("/metrics")).text
    assert 'path="/metrics"' not in text_body


async def test_unmatched_path_is_bucketed(api):
    """404 没有 route，必须落到固定标签上，不能用原始路径。"""
    await api.get("/api/v1/no-such-endpoint-xyz")
    text_body = (await api.get("/metrics")).text
    assert 'path="__unmatched__"' in text_body
    assert "no-such-endpoint-xyz" not in text_body


# ── 基数控制 ──────────────────────────────────────────────────────────────


async def test_path_label_uses_route_template_not_raw_id(api, catalog, buyers):
    """订单号不能出现在指标里——这是本任务最容易写错、后果最严重的一处。"""
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 1)

    await api.get(f"/api/v1/orders/{order_no}", headers=auth(token))
    text_body = (await api.get("/metrics")).text

    assert 'path="/api/v1/orders/{order_no}"' in text_body
    assert order_no not in text_body, "原始订单号进了指标标签，时间序列会无限增长"


async def test_in_progress_returns_to_zero(api):
    """在途请求必须在 `finally` 里减回去，否则一次异常就把 Gauge 永久抬高。"""
    await api.get("/health")
    assert value("http_requests_in_progress") == 0


# ── 业务指标 ──────────────────────────────────────────────────────────────


async def test_gate_reject_is_counted(api, catalog, buyers, redis_client):
    """闸门拒绝要单独计数，且请求根本没进事务。"""
    sku_id, _ = catalog
    _, token = buyers[0]
    # 投影设 0 → 闸门终局拒绝（不进 MySQL）
    await redis_client.set(stock_key(sku_id), 0)

    before = value("stock_gate_decisions_total", decision="reject")
    response = await api.post(
        "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
    )

    assert response.status_code == 409
    assert response.json()["error"]["details"]["source"] == "gate"
    assert value("stock_gate_decisions_total", decision="reject") - before == 1


async def test_gate_fail_open_is_counted_separately(api, catalog, buyers, redis_client):
    """没有投影时走 fail-open，不能记成 pass。

    `fail_open` 比例上升意味着削峰能力正在消失。合并进 `pass` 的话，
    面板上只会看到「一切正常」，直到 DB 被打挂。
    """
    sku_id, _ = catalog
    _, token = buyers[0]
    await redis_client.delete(stock_key(sku_id))

    before = value("stock_gate_decisions_total", decision="fail_open")
    response = await api.post(
        "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
    )

    assert response.status_code == 201, response.text
    assert value("stock_gate_decisions_total", decision="fail_open") - before >= 1


async def test_reserve_ok_and_insufficient_are_counted(api, catalog, buyers, factory):
    """成功与库存不足归到不同结果；失败路径不能记成成功。"""
    sku_id, _ = catalog
    _, token = buyers[0]

    ok_before = value("stock_operations_total", op="reserve", result="ok")
    await create_order(api, sku_id, token, 1)
    assert value("stock_operations_total", op="reserve", result="ok") - ok_before == 1

    # 构造「DB 侧也不够」：投影删掉走 fail-open，再把库存清零。
    # 用 init_stock 而不是手写 UPDATE——手动改 available 会撞上守恒 CHECK
    # （available + reserved + sold = total），测的就不是业务逻辑了。
    async with factory() as session:
        await init_stock(session, sku_id, 0, allow_existing=True)
        await session.commit()

    ins_before = value("stock_operations_total", op="reserve", result="insufficient")
    response = await api.post(
        "/api/v1/orders", json=body(sku_id, 1), headers=pay_headers(token)
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["details"]["source"] == "mysql"
    assert (
        value("stock_operations_total", op="reserve", result="insufficient")
        - ins_before
        == 1
    )


async def test_replay_is_counted_separately(api, catalog, buyers):
    """幂等命中记 `replay`，不记 `ok`。

    两者混在一起会让「请求量 vs 实际扣减量」的比值失去意义——客户端重试
    看起来就像真实的购买力。
    """
    sku_id, _ = catalog
    _, token = buyers[0]
    headers = pay_headers(token)

    first = await api.post("/api/v1/orders", json=body(sku_id, 1), headers=headers)
    assert first.status_code == 201

    before = value("stock_operations_total", op="reserve", result="replay")
    second = await api.post("/api/v1/orders", json=body(sku_id, 1), headers=headers)

    assert second.status_code == 200  # 幂等命中
    assert second.json()["order_no"] == first.json()["order_no"]
    assert value("stock_operations_total", op="reserve", result="replay") - before == 1


async def test_settle_outcome_is_counted(api, catalog, buyers):
    """支付结算成功记 `settle/ok`；重复结算记 `replay`。"""
    sku_id, _ = catalog
    _, token = buyers[0]
    order_no = await create_order(api, sku_id, token, 1)

    ok_before = value("stock_operations_total", op="settle", result="ok")
    paid = await api.post(f"/api/v1/orders/{order_no}/pay", headers=auth(token))
    assert paid.status_code == 200, paid.text
    assert value("stock_operations_total", op="settle", result="ok") - ok_before == 1

    # 网关重复投递：同一个回调打第二次
    replay_before = value("stock_operations_total", op="settle", result="replay")
    again = await api.post(
        f"/api/v1/orders/{order_no}/pay/callback",
        headers={"X-Payment-Signature": settings.payment_callback_secret},
    )
    assert again.status_code == 200, again.text
    assert (
        value("stock_operations_total", op="settle", result="replay") - replay_before
        == 1
    )


async def test_cache_lookups_counted_and_split(api, catalog, require_redis):
    """缓存 miss → hit，且按「一次业务查询」计数。

    一次请求只记一次：`get_detail` 内部有双重检查和抢占等待，按 Redis 调用
    次数记的话分母会虚大，命中率被低估。
    """
    _, product_id = catalog
    miss_before = value("cache_lookups_total", state="miss")
    hit_before = value("cache_lookups_total", state="hit")

    await api.get(f"/api/v1/products/{product_id}")
    await api.get(f"/api/v1/products/{product_id}")

    assert value("cache_lookups_total", state="miss") - miss_before == 1
    assert value("cache_lookups_total", state="hit") - hit_before == 1


# ── outbox 采集 ───────────────────────────────────────────────────────────


async def test_outbox_pending_is_collected_by_status(factory, monkeypatch):
    """表存在时按状态计数写进 Gauge；当前不存在的状态要归零。

    采集器读的是 `SessionLocal`（生产库），测试里换成测试库的 factory，
    否则断言的是另一套数据。
    """
    from datetime import datetime

    from sqlalchemy import select, text

    from app.core.events import Event, EventType
    from app.models.outbox import Outbox, OutboxStatus
    from app.services.outbox import enqueue

    async with factory() as session:
        for _ in range(2):
            enqueue(
                session,
                Event.create(
                    EventType.ORDER_PAID,
                    aggregate_type="order",
                    aggregate_id="A1",
                    payload={"order_no": "A1"},
                    occurred_at=datetime(2026, 12, 8, 10, 0, 0),
                ),
            )
        await session.commit()

    async with factory() as session:
        rows = list((await session.scalars(select(Outbox).order_by(Outbox.id))).all())
        rows[0].status = OutboxStatus.SENT
        await session.commit()

    monkeypatch.setattr(m, "SessionLocal", factory)
    m._last_outbox_refresh = 0.0  # 绕过 5s 节流
    await m.refresh_outbox_pending()

    assert value("outbox_pending", status="PENDING") == 1
    assert value("outbox_pending", status="SENT") == 1
    assert value("outbox_pending", status="FAILED") == 0  # 未出现的状态归零

    async with factory() as session:
        await session.execute(text("DELETE FROM outbox"))
        await session.commit()
