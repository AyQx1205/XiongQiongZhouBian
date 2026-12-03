"""闸门脚本的静态约束（T08 验收①）。

这条检查放在单元测试里而不是集成测试：它不依赖 Redis，也不依赖数据库，
只是**读一遍脚本源码**。但它防的是一类致命改动——有人为了让闸门"更准"
而加了一个 `DECRBY`，Redis 立刻从可丢弃缓存变成参与状态变更的记账本，
MySQL 失败时库存永久错账且没有回补路径（§4.4.3）。
"""

from app.services.projection import (
    GATE_LUA,
    PROJECT_LUA,
    _strip_lua_comments,
    gate_script_is_read_only,
)

WRITE_COMMANDS = ("DECRBY", "INCRBY", "SET ", "DEL ", "INCR ", "DECR ", "HSET", "LPUSH")


def test_gate_script_is_read_only():
    assert gate_script_is_read_only()

    code = _strip_lua_comments(GATE_LUA).upper()
    for command in WRITE_COMMANDS:
        assert command not in code, f"gate.lua 出现了写命令 {command}"


def test_gate_script_only_reads_via_get():
    code = _strip_lua_comments(GATE_LUA).upper()
    assert "GET" in code
    assert "EVAL" not in code  # 嵌套 eval 会绕过上面的检查


def test_project_script_guards_against_missing_key():
    """`DECRBY` 对不存在的 Key 会创建负数，project.lua 必须用 EXISTS 挡住。"""
    code = _strip_lua_comments(PROJECT_LUA).upper()
    assert "EXISTS" in code
    assert "INCRBY" in code


def test_gate_returns_documented_values():
    """三种返回值的约定不能漂移：-1 fail-open / 0 拒绝 / 1 放行。"""
    code = _strip_lua_comments(GATE_LUA)
    assert "return -1" in code
    assert "return 0" in code
    assert "return 1" in code
