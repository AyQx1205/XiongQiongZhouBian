"""时间源相关的单元测试。

数据库时钟本身需要真实 MySQL 才能验证，这里只锁住「订单号的时间前缀
来自调用方传入的时钟」这个契约——传错时钟会让订单号与 `expire_at` 分属
两个时区，排查时极难发现。
"""

from datetime import datetime

from app.services.order import generate_order_no


def test_generate_order_no_uses_given_clock() -> None:
    now = datetime(2026, 1, 2, 3, 4, 5)
    order_no = generate_order_no(now)

    assert order_no.startswith("20260102030405")
    # 14 位时间 + 10 位随机 hex
    assert len(order_no) == 24


def test_generate_order_no_is_unique_for_same_second() -> None:
    now = datetime(2026, 1, 2, 3, 4, 5)
    assert len({generate_order_no(now) for _ in range(100)}) == 100
