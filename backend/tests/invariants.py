"""四条不变式的可执行版本（§4.6）。

所有库存相关的测试最终都归结为「跑完之后这四条是否成立」。把它抽成函数，
而不是在每个测试里重写 SQL —— 一旦不变式的定义变了（比如 ② 漏了 `PAYING`
这种事故），只需要改一处。

返回的是**差异条数**，全 0 才算通过。直接断言「相等」在失败时给不出
具体是哪个 SKU 出了问题，排查成本高得多。
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SOLD_STATES = "('PAID','FULFILLED','COMPLETED')"
RESERVED_STATES = "('RESERVED','PAYING')"


async def invariant_diffs(session: AsyncSession) -> dict[str, int]:
    """返回 {不变式编号: 违反条数}。"""
    conservation = await session.scalar(
        text(
            "SELECT COUNT(*) FROM inventory "
            "WHERE available + reserved + sold <> total"
        )
    )

    # ② 预占与订单一致。★ 必须包含 PAYING：支付中的库存仍然占着，
    #    漏掉它任何一笔支付中的订单都会让这里误报。
    reserved = await session.scalar(
        text(
            f"""
            SELECT COUNT(*) FROM inventory i
             WHERE i.reserved <> (
               SELECT COALESCE(SUM(oi.qty), 0)
                 FROM order_items oi
                 JOIN orders o ON o.order_no = oi.order_no
                WHERE oi.sku_id = i.sku_id AND o.state IN {RESERVED_STATES}
             )
            """
        )
    )

    # ③ 售出与已支付订单一致
    sold = await session.scalar(
        text(
            f"""
            SELECT COUNT(*) FROM inventory i
             WHERE i.sold <> (
               SELECT COALESCE(SUM(oi.qty), 0)
                 FROM order_items oi
                 JOIN orders o ON o.order_no = oi.order_no
                WHERE oi.sku_id = i.sku_id AND o.state IN {SOLD_STATES}
             )
            """
        )
    )

    return {
        "①守恒": int(conservation or 0),
        "②预占": int(reserved or 0),
        "③售出": int(sold or 0),
    }


async def assert_invariants(session: AsyncSession) -> None:
    diffs = await invariant_diffs(session)
    assert all(v == 0 for v in diffs.values()), f"不变式被破坏：{diffs}"
