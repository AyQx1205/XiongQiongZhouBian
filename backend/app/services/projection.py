"""Redis 闸门 + 库存投影（§4.4）。

三个部件：

| 部件 | 作用 | 失败时的行为 |
|---|---|---|
| `StockGate` | 入口预检，削峰 | fail-open（放行，让 DB 裁决） |
| `StockProjection.project` | COMMIT 后同步 Redis | 任一失败 → `DEL`（退回 fail-open） |
| `StockProjection.rebuild` | 用 DB 重建 Redis | 3 次校验不过 → `DEL` |

**核心不变式：`Redis.available >= MySQL.available`。** 它成立的唯一前提是
「投影只在 COMMIT 之后扣减」。任何在事务内扣 Redis 的写法都会打破它，
并把「误放行」变成「误拒」——有货卖不出去，比多打几次 DB 严重得多。

`rebuild` 的 version 校验是这条不变式的另一半：`SET` 可能覆盖掉并发的
`INCRBY`（释放归还），把值写低。所以写完必须重读 version，变了就重做。
"""

import asyncio
import enum
import logging
import uuid
from collections.abc import Iterable
from pathlib import Path

import redis.asyncio as aioredis
from redis.exceptions import NoScriptError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.metrics import observe_gate
from app.models.inventory import Inventory

logger = logging.getLogger(__name__)

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
GATE_LUA = (SCRIPTS_DIR / "gate.lua").read_text(encoding="utf-8")
PROJECT_LUA = (SCRIPTS_DIR / "project.lua").read_text(encoding="utf-8")

# Lua 写命令清单：用于静态校验 gate.lua 是只读的（T08 验收①）
GATE_FORBIDDEN_COMMANDS = ("DECRBY", "INCRBY", "SET ", "DEL ", "INCR ", "DECR ")


class GateDecision(enum.IntEnum):
    REJECT = 0  # 终局拒绝，不查 DB
    PASS = 1  # 放行，由 MySQL 裁决
    FAIL_OPEN = -1  # 无投影 / Redis 异常 → 放行


# 枚举 → 指标标签。用映射而不是 `decision.name.lower()`：枚举名改了
# 指标标签就跟着变，Grafana 的查询会静默失效（返回 no data，不报错）。
_GATE_LABEL = {
    GateDecision.REJECT: "reject",
    GateDecision.PASS: "pass",
    GateDecision.FAIL_OPEN: "fail_open",
}


def stock_key(sku_id: uuid.UUID) -> str:
    return f"stock:{sku_id}"


class StockGate:
    """只读闸门。除了 GET（在 Lua 里）不产生任何 Redis 写。"""

    def __init__(self, redis: aioredis.Redis) -> None:
        self.redis = redis
        self._sha: str | None = None

    async def _ensure_script(self) -> str:
        if self._sha is None:
            self._sha = await self.redis.script_load(GATE_LUA)
        return self._sha

    async def check(self, sku_id: uuid.UUID, qty: int) -> GateDecision:
        try:
            sha = await self._ensure_script()
            try:
                raw = await self.redis.evalsha(sha, 1, stock_key(sku_id), qty)
            except NoScriptError:
                # Redis 重启 / SCRIPT FLUSH 后需要重新加载
                self._sha = await self.redis.script_load(GATE_LUA)
                raw = await self.redis.evalsha(
                    self._sha, 1, stock_key(sku_id), qty
                )
            # 计数放在 `int(raw)` 转换之后：Lua 返回的脏值（比如脚本被替换成
            # 返回字符串）会走下面的 except 记成 fail_open，不该被记成一次
            # 成功的放行/拒绝。
            decision = GateDecision(int(raw))
            observe_gate(_GATE_LABEL.get(decision, "fail_open"))
            return decision
        except Exception as exc:  # noqa: BLE001 — 闸门故障绝不能变成下单故障
            # fail-open 单独计数：它的比例持续上升意味着投影失效（Redis 抖动、
            # Key 被清），此时「拦截率下降」不是好事，而是削峰能力正在消失。
            observe_gate("fail_open")
            logger.warning(
                "gate unavailable, fail-open",
                extra={"extra_fields": {"sku": str(sku_id), "err": type(exc).__name__}},
            )
            return GateDecision.FAIL_OPEN


class StockProjection:
    """Redis 库存投影。可丢弃——`FLUSHALL` 只影响削峰，不影响正确性。"""

    def __init__(
        self,
        redis: aioredis.Redis,
        session_factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self.redis = redis
        self.session_factory = session_factory
        self._sha: str | None = None

    # ── 写投影 ─────────────────────────────────────────────────────────────

    async def _ensure_script(self) -> str:
        if self._sha is None:
            self._sha = await self.redis.script_load(PROJECT_LUA)
        return self._sha

    async def project(self, sku_id: uuid.UUID, delta: int) -> int | None:
        """事务 COMMIT 之后调用。`delta` 为负表示扣减，正表示归还。

        任何失败都 `DEL` 而不是保留旧值：

        | 方向 | 保留旧值的后果 |
        |---|---|
        | 扣减失败 | 旧值偏高，安全但基线已错 |
        | 归还失败 | **旧值偏低 → 闸门会误拒** |

        两个方向都不能留，所以统一删掉、退回 fail-open。
        """
        try:
            sha = await self._ensure_script()
            try:
                result = await self.redis.evalsha(sha, 1, stock_key(sku_id), delta)
            except NoScriptError:
                self._sha = await self.redis.script_load(PROJECT_LUA)
                result = await self.redis.evalsha(
                    self._sha, 1, stock_key(sku_id), delta
                )

            if int(result) == -1:
                # Key 本就不存在 → 该 SKU 已在 fail-open，无需处理
                return None
            return int(result)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "projection write failed, dropping key",
                extra={"extra_fields": {"sku": str(sku_id), "err": type(exc).__name__}},
            )
            await self._safe_delete(sku_id)
            return None

    async def _safe_delete(self, sku_id: uuid.UUID) -> None:
        try:
            await self.redis.delete(stock_key(sku_id))
        except Exception:  # noqa: BLE001 — 删不掉也没关系，下次 rebuild 会覆盖
            logger.warning("failed to delete projection key")

    # ── 重建 ───────────────────────────────────────────────────────────────

    async def _read_state(self, sku_id: uuid.UUID) -> tuple[int, int] | None:
        """读 `(available, version)`。

        **每次都用新 session**。MySQL 默认 REPEATABLE READ，同一个事务内
        两次 SELECT 读到的是同一个快照——如果复用 session，写后校验永远
        看不到并发提交，version 会一直"相等"，校验形同虚设。
        """
        async with self.session_factory() as session:
            row = (
                await session.execute(
                    select(Inventory.available, Inventory.version).where(
                        Inventory.sku_id == sku_id
                    )
                )
            ).first()
            return (int(row[0]), int(row[1])) if row else None

    async def _read_version(self, sku_id: uuid.UUID) -> int | None:
        async with self.session_factory() as session:
            value = await session.scalar(
                select(Inventory.version).where(Inventory.sku_id == sku_id)
            )
            return int(value) if value is not None else None

    async def rebuild(self, sku_id: uuid.UUID, *, attempts: int = 3) -> bool:
        """用 DB 的 `available` 覆盖 Redis，带写后 version 校验。

        为什么需要校验（§4.4.4 的完整反例）：

            1. rebuild 读到 DB available = 90
            2. 某个释放事务提交：DB available = 100，随后 INCRBY Redis（90 → 100）
            3. rebuild SET 90                     ← 覆盖掉刚才的 INCRBY
            4. 结果 Redis = 90 < DB = 100          ← 偏低 → 闸门误拒

        校验发现 version 变了就重做；3 次仍不稳则 `DEL`。**绝不"就用最后
        一次的值"**——最后一次 SET 之后仍可能有事务提交，那个值可能偏低。
        在「可能误拒」与「暂时不削峰」之间，永远选后者。
        """
        for _ in range(attempts):
            state = await self._read_state(sku_id)
            if state is None:
                # inventory 行不存在 → 该 SKU 未开售，不该有投影
                await self._safe_delete(sku_id)
                return False
            available, version = state

            await self.redis.set(stock_key(sku_id), available)

            if await self._read_version(sku_id) == version:
                return True

        await self._safe_delete(sku_id)
        return False

    async def rebuild_all(self) -> int:
        async with self.session_factory() as session:
            sku_ids = list((await session.scalars(select(Inventory.sku_id))).all())

        succeeded = 0
        for sku_id in sku_ids:
            if await self.rebuild(sku_id):
                succeeded += 1
        logger.info(
            "projection rebuilt on startup",
            extra={"extra_fields": {"total": len(sku_ids), "ok": succeeded}},
        )
        return succeeded

    async def find_understated(self, *, batch_size: int = 500) -> list[dict]:
        """找出 `Redis < DB.available` 的 SKU —— 不变式 ④ 的违反者。

        这是**软约束**：偏低会让闸门误拒（有货卖不出去），偏高只是多打几次
        DB。所以偏低一定要告警，偏高不用管。

        什么时候会偏低：有人在 `COMMIT` 之前就扣了 Redis，或者 `rebuild` 的
        `SET` 覆盖了并发的 `INCRBY`（后者已由 version 校验防住）。两种都是
        代码 bug，不是运行时抖动。

        返回 `[]` 表示全部正常。`Key 不存在` 不算违反——那是 fail-open，安全。
        """
        async with self.session_factory() as session:
            rows = list(
                (
                    await session.execute(
                        select(Inventory.sku_id, Inventory.available)
                    )
                ).all()
            )

        violations: list[dict] = []
        for chunk in _chunks(rows, batch_size):
            keys = [stock_key(row[0]) for row in chunk]
            values = await self.redis.mget(keys)
            for (sku_id, available), raw in zip(chunk, values):
                if raw is None:  # 无投影 = fail-open，不构成「低估」
                    continue
                if int(raw) < int(available):
                    violations.append(
                        {
                            "sku_id": sku_id,
                            "redis": int(raw),
                            "mysql": int(available),
                            "gap": int(available) - int(raw),
                        }
                    )
        return violations

    async def rebuild_missing(self, *, batch_size: int = 1000) -> int:
        """补建「DB 有、Redis 没有」的 Key（§4.4.5）。

        只检测「不存在」，不比对数值：偏低已由 `rebuild` 的 version 校验挡住，
        偏高无害。逐值比对是 O(n) 双向读，成本高一个数量级，收益为零。

        为什么用定期全量扫描而不是「DEL 时写待重建集合」：`DEL` 的触发原因
        很可能就是 Redis 异常，此时写集合同样会失败，标记直接丢了。
        """
        async with self.session_factory() as session:
            sku_ids = list((await session.scalars(select(Inventory.sku_id))).all())

        rebuilt = 0
        for chunk in _chunks(sku_ids, batch_size):
            keys = [stock_key(sku_id) for sku_id in chunk]
            # 用 MGET 而不是 EXISTS：`EXISTS k1 k2` 返回的是**存在个数**，
            # 不是逐 key 的布尔列表，拿它 zip 会把 int 当迭代器（TypeError）。
            # MGET 一次往返拿到每个 key 的值，None 即缺失。
            values = await self.redis.mget(keys)
            for sku_id, value in zip(chunk, values):
                if value is None:
                    if await self.rebuild(sku_id):
                        rebuilt += 1
        if rebuilt:
            logger.info(
                "projection repaired",
                extra={"extra_fields": {"rebuilt": rebuilt}},
            )
        return rebuilt

    async def run_missing_detector(
        self, *, interval: float = 60.0
    ) -> None:
        """后台协程：每 `interval` 秒补一次缺失的投影。

        放在 lifespan 里而不是 Celery：P2 阶段还没有 MQ 容器，而这个循环
        只依赖 Redis + 一个只读 DB 查询，进程内跑足够。
        """
        while True:
            try:
                await asyncio.sleep(interval)
                await self.rebuild_missing()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 循环不能因为一次失败就退出
                logger.exception("missing-projection detector failed")


def _chunks(items: list, size: int) -> Iterable[list]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _strip_lua_comments(source: str) -> str:
    """去掉 `--` 行注释，只留可执行代码。

    注释里会提到 "DECRBY / SET" 这类词（用来解释为什么不能写），如果不剥离，
    静态检查会把文档当成违规。这里没有字符串字面量，按行截断就够。
    """
    return "\n".join(line.split("--", 1)[0] for line in source.splitlines())


def gate_script_is_read_only() -> bool:
    """静态校验：`gate.lua` 的可执行部分不能出现任何写命令（T08 验收①）。"""
    code = _strip_lua_comments(GATE_LUA).upper()
    return not any(cmd in code for cmd in GATE_FORBIDDEN_COMMANDS)
