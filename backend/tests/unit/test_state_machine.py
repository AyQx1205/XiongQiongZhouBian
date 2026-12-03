"""订单状态机的纯逻辑验证（不需要数据库）。

状态机的错误有两类，这里覆盖第一类：

1. **边集写错**（本文件）——多一条或少一条合法边。多一条 `PAYING→CANCELLED`
   会允许「钱已扣、单已关」；少一条 `PAYING→RESERVED` 会让支付失败后订单
   永远卡在 `PAYING`。这类错误纯靠读代码很难发现，用矩阵断言一次锁死。
2. **条件更新的原子性**（integration/test_reservation.py）——两个并发流程
   同时迁移。
"""

from app.models.order import OrderState
from app.services.order import VALID_TRANSITIONS

# 与 §5.1 的表格逐条对应
EXPECTED_EDGES = {
    (OrderState.CREATED, OrderState.RESERVED),
    (OrderState.CREATED, OrderState.REJECTED),
    (OrderState.RESERVED, OrderState.PAYING),
    (OrderState.RESERVED, OrderState.CANCELLED),
    (OrderState.PAYING, OrderState.PAID),
    (OrderState.PAYING, OrderState.RESERVED),
    (OrderState.PAID, OrderState.FULFILLED),
    (OrderState.FULFILLED, OrderState.COMPLETED),
}

TERMINAL_STATES = {OrderState.COMPLETED, OrderState.CANCELLED, OrderState.REJECTED}


def test_edge_set_matches_spec():
    actual = {
        (from_state, to_state)
        for from_state, targets in VALID_TRANSITIONS.items()
        for to_state in targets
    }
    assert actual == EXPECTED_EDGES


def test_paying_cannot_be_cancelled():
    """本项目最危险的一条边：支付进行中允许取消 → 钱已扣、单已关。"""
    assert OrderState.CANCELLED not in VALID_TRANSITIONS[OrderState.PAYING]


def test_paying_can_fall_back_to_reserved():
    """支付明确失败后必须能退回，否则订单永远卡在 PAYING。"""
    assert OrderState.RESERVED in VALID_TRANSITIONS[OrderState.PAYING]


def test_terminal_states_have_no_outgoing_edges():
    for state in TERMINAL_STATES:
        assert VALID_TRANSITIONS[state] == set(), f"{state} 不应该有出边"


def test_every_state_is_declared():
    """枚举新增状态却忘了在 VALID_TRANSITIONS 里登记，会 KeyError。"""
    assert set(VALID_TRANSITIONS) == set(OrderState)
