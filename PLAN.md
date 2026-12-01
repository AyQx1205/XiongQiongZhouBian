# PLAN.md — 分布式电商后端二次开发计划（v3.1 修订版）

> 基线：`main@d6f34c7`（应用代码 550 行，6 个 API，1/6 服务有实现）
> 前置：`PROJECT_AUDIT.md`（问题编号 SEC-xx / BUG-xx / ARCH-xx / OPS-xx 沿用）
> 版本：**v3.1｜2026-12-01｜仅修订计划，未改动任何业务代码**
> v3 被本文件取代。v3.1 相对 v3 的核心变化：**修复 outbox 的三个致命缺陷（NULL 永不领取、事务内等 confirm、FAILED 停止重试）**，
> **把"幂等返回语义"从注释级约定提升为接口契约**，**引入 PAYING 消除支付与取消的竞争**，**给 Redis 故障定义明确的降级与恢复边界**。

---

## 0. 修订摘要（对应本轮 14 项要求）

| # | 要求 | v3 的实际问题（已复核原文） | v3.1 处理 | 详节 |
|---|---|---|---|---|
| 1 | FAILED 不能停止自动重试 | §6.1 承诺"事件不丢（最终被投递）"，§6.4 又写"超 10 次置 FAILED"——`FAILED` 不再被 claim，**承诺与实现自相矛盾**；且失败计数天然无上限，任何"永久失败"都会让承诺变成空话 | **唯一终态是 `SENT`**。`FAILED` 重定义为"降级为固定 60s 低频重试 + 告警"，仍被 publisher 领取。承诺表述改为"**只要 broker 最终可达，事件最终必被投递**" | §6.1 §6.4 |
| 2 | 事务内不等 confirm | §6.2 在 `BEGIN ... publish → wait_for_confirms(5s) → UPDATE → COMMIT` 里做网络等待，持锁时间 = broker RT（不可控） | 改**三段式**：短事务 claim（标 `IN_FLIGHT` + lease）→ **事务外** publish+confirm → 短事务写回结果。事务内零网络 IO | §6.2 |
| 3 | `next_retry_at` 必须有默认值 | §4.1 写 `next_retry_at DATETIME(3)`（可为 NULL）。claim 条件 `next_retry_at <= NOW(3)` 对 NULL 求值为 **UNKNOWN** → **所有新写入的事件永远不被领取**，outbox 全量静默积压 | `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`；禁止任何 `UPDATE` 把它置 NULL。这是 v3 最隐蔽的致命缺陷 | §4.1 §6.2 |
| 4 | 统一 RELEASED / EXPIRED | v3 同时存在 `RELEASED` 与 `EXPIRED`，两者对库存的效果完全相同，只差一个标签；导致 §4.6、§8.2、T21 三处对"超时"用了不同的状态名，任何 `WHERE state IN (...)` 都可能漏一个 | **合并为 `RELEASED`**，原因移入 `release_reason ENUM('USER_CANCEL','TIMEOUT','LATE_RESERVATION','COMPENSATION')`。Reservation 由 5 态降为 **4 态** | §3.3 §8.1 |
| 5 | settle / release 重复调用的返回语义 | v3 只写"affected=0 → 拒绝（409）"与"affected=0 → 幂等成功"，两条互相矛盾地覆盖了同一分支，且未覆盖"已 CONFIRMED 再 release" | 给出**决策表**：settle 重复 → **200 幂等成功**；release 已 CONFIRMED → **409 拒绝**；release 已 RELEASED → 200 幂等成功 | §4.3 §4.4 §8.4 |
| 6 | 支付与取消的竞争 | v3 的 `RESERVED → PAID` 是一步跳，支付回调期间用户取消 / beat 超时释放可以同时发生 → 钱已付、货已还（或反之） | 引入 **`PAYING`**：`RESERVED → PAYING → PAID`。`PAYING` 期间**禁止普通取消**（409 `PAYMENT_IN_PROGRESS`）与**禁止超时释放**（beat 不扫 `PAYING`）；支付 90s 无终态由 `pay_deadline` 收敛回 `RESERVED` | §3.5 §8.1 §8.2 |
| 7 | Redis 故障不能阻塞 ready | v3 T05 验收写"Redis 停止时 `/health/ready`=503"，与 §5.4 的"Redis 挂了 fail-open 继续服务"**直接矛盾**：ready=503 → nginx 不路由 → fail-open 永远走不到 | 健康检查分**硬依赖/软依赖**：`ready` 只看 MySQL（+ 迁移完成）；Redis/MQ 归软依赖，通过 `degraded` + 指标暴露 | §2.5 |
| 8 | `gate.lua` 如何识别 `inv:drift` | v3 §5.4 称"`inv:drift` 里的 SKU 闸门临时旁路"，但 §4.5 的脚本**没有任何 drift 判断**，纯属描述与实现脱节 | 不需要 `SISMEMBER`：哨兵命中漂移时 **`DEL inv:stock:{sku}`**，脚本已有的 `HGET 缺失 → -1 → fail-open` 天然完成旁路。`inv:drift` 只是"待重建队列"，闸门不读它 | §5.4 §4.5 |
| 9 | retry 发布 confirm 失败/超时 | v3 写"confirm 失败 → `nack(requeue=False)` → DLQ"。但 **confirm 超时时 retry 副本可能已存在** → 原消息进 DLQ 制造假死信，人工重放即二次处理，且污染 DLQ 统计 | 区分三态：**confirm 成功 → ack**；**明确 nack → 确定未入队 → `requeue=True`**；**超时/异常 → 不确定 → 一律按"未入队"处理（保留原消息）**，重复 retry 副本由幂等吸收。用 `x-route-attempts` 上限 3 收口热循环 | §7.5 |
| 10 | 消费失败必须先回滚事务再发重试 | v3 的 `catch` 块直接 publish，**没有 ROLLBACK**。若 `processed_messages` 随事务被提交，重投时 `INSERT IGNORE` 冲突 → 直接 ack → **业务代码永不执行，消息静默消失** | catch 块首句 **`ROLLBACK`** + `session.close()`，之后再 publish；顺序固化为 `ROLLBACK → publish+confirm → ack` | §6.3 |
| 11 | Redis 重建失败的恢复策略；version 覆盖所有修改 | v3 只说"重建"，未定义失败怎么办；`version` 只在 3 条 UPDATE 里自增，补货/初始化等路径未覆盖 → 写后校验会误判 | 三级恢复策略（原地重试 3 轮 → 保留 drift 下轮再试 → 分批全量）；`version` 覆盖**所有**改 `inventory` 的语句，并用 grep 静态校验 | §5.3 |
| 12 | 每个 SKU 的 UPDATE 都要查 affected rows | v3 只写"任一 UPDATE 影响 0 行 → ROLLBACK"，措辞是"0 行"而非"≠1 行"，且未要求逐条断言 | 逐条断言 **`affected == 1`**；语句数必须等于 item 行数；任一不等立即 `ROLLBACK` 并打指标 | §4.2 §4.3 §4.4 |
| 13 | T09 并发测试必须用真 MySQL | v3 T09 放在 `tests/unit/`，暗示可用 SQLite/mock session——而**行级锁、CHECK 约束、死锁重试在 SQLite 上全部不存在**，测了也证明不了超卖 | T09 拆为 unit（闸门/纯函数）+ **integration（testcontainers MySQL，200 真实并发连接）**；验收明确"禁止 SQLite/mock session" | T09 §12 |
| 14 | 监控要覆盖所有未投递消息 | v3 指标是 `outbox_pending_gauge`（只数 PENDING），一旦状态变 `FAILED` 就从面板消失——**越严重越不可见** | 改为 `outbox_unsent_gauge`（`status <> 'SENT'`）+ `outbox_oldest_unsent_age_seconds` | §6.4 T25 |

**已按你的指定关闭 D2–D9**（§15）：UUID `CHAR(32)` / release 同步 HTTP / 每服务单 publisher / 共享 Internal Token / 15 分钟 TTL / 只修 P0 / 哨兵 5s / 不允许二次预占。

---

## 1. 技术栈与边界（不变）

**技术栈**：Python 3.12 / FastAPI / MySQL 8.0 / Redis 7 / RabbitMQ 3.13 / Celery / SQLAlchemy 2.0 (async) / Docker Compose / Locust / Prometheus + Grafana。

**服务数：4 个**（不增不减）。

| 服务 | 端口 | 独占职责 | 独占资源 | 状态 |
|---|---|---|---|---|
| user-service | 8001 | 认证、JWT、用户资料 | `users_db` | 复用现有 |
| product-service | 8002 | SPU/SKU、类目、上下架 | `products_db` | 新建 |
| inventory-service | 8003 | **库存唯一管理者**：预占/释放/结算、库存表、库存投影、闸门脚本 | `inventory_db`、`inv:*` Key 空间 | 新建 |
| order-service | 8004 | 订单生命周期、状态机、outbox、下单幂等 | `orders_db`、`idem:order:*` | 新建 |

**明确不做**：payment-service、delivery-service、notification-service、服务网格、CDC、分库分表。

---

## 2. 设计原则

### 2.1 原则一：数量变更与状态迁移必须同事务

> **任何改变 `inventory` 四个数量字段的操作，必须与对应 `stock_reservation` 的状态迁移在同一个 MySQL 事务内提交。禁止拆成两个事务。**

推论：预占 / 释放 / 结算各为**一个**事务，各自内部包含 `INSERT/UPDATE reservation` + N 条 `UPDATE inventory` + `INSERT outbox`。

**为什么**：拆成两段就必须回答"第一段成功、第二段失败怎么办"，于是需要 `RESERVING` 中间态、补偿扫描、marker 存根、幂等去重四套机制。合成一个事务后，这四套机制**同时消失**——不是设计得更好，而是问题不存在了。

代价：单事务持锁含多条 UPDATE。单 SKU < 2ms，多 SKU（≤10）< 5ms。若出现 > 50 SKU 的订单，改为"拆单预占"而不是"拆事务"。

### 2.2 原则二：Redis 只可否决，不可批准（单向闸门）

> **Redis 的任何返回值都不能成为"库存足够"的最终依据；只有 MySQL 的 `UPDATE ... WHERE available >= N` 能批准占用。**

| Redis 说的话 | v3.1 的实际动作 |
|---|---|
| 不足 | 快路径否决 → **必须去 MySQL 复核**（见下） |
| 足够 | 不被采信，照常走 MySQL 裁决 |
| 缺失 / 超时 / 宕机 | **fail-open**，直接走 MySQL |

**为什么被否决后还要复核**：若"否决即终局"，投影一旦陈旧就会**把有货的请求拒掉**（可用性损失）。复核只发生在被否决的少数请求上：MySQL 够 → 说明投影陈旧 → 标 drift 继续；MySQL 不够 → 真拒绝。

### 2.3 原则三：事务内不做跨服务调用（也不做任何网络 IO）

`orders` 事务里发 HTTP 会让连接持有时间取决于网络 RTT。**v3.1 把这条原则扩展到 publisher**：outbox 的 `publish + confirm` 也不许在事务内（§6.2）——confirm 的等待时间同样不可控。

### 2.4 库存所有权边界

```
order-service  可以：HTTP 调 /internal/*（settle / release / 查询 / 重建）
order-service  禁止：读写任何 inv:* Key、持有库存表、执行库存脚本
                     （其 Redis 仅用于下单幂等，前缀 idem:order:*）
inventory-service 独占：inv:stock:*、inv:drift、shared/scripts/gate.lua
                         inventory、stock_reservation、stock_reservation_item、outbox 四张表
```

**可静态验证**（写进 T12 验收）：
```bash
grep -rn "inv:stock\|inv:drift" services/ | grep -v services/inventory-service/   # 必须无输出
grep -rn "HINCRBY" services/                                                       # 只命中 stock_projection.py
```

**内部接口鉴权**：`/internal/*` 要求 `X-Internal-Token` + 调用方服务名头（**D5 已定：共享 Token**）。

### 2.5 健康检查：硬依赖决定 ready，软依赖只降级（要求 7）

> **`/health/ready` 只反映"缺了就无法正确服务"的依赖。能降级工作的依赖绝不能出现在 ready 里——否则负载均衡会把流量摘走，降级逻辑永远执行不到。**

| 服务 | 硬依赖（决定 ready） | 软依赖（降级，不影响 ready） |
|---|---|---|
| user-service | MySQL、迁移完成 | Redis（令牌缓存，可丢） |
| product-service | MySQL、迁移完成 | — |
| inventory-service | **MySQL、迁移完成** | **Redis（闸门 + 投影，可丢）**、RabbitMQ（消费暂停但 HTTP 仍可用） |
| order-service | MySQL、迁移完成 | Redis（幂等缓存）、RabbitMQ（outbox 积压但下单仍可用） |

- `/health/live` → 进程存活，恒 200。
- `/health/ready` → 硬依赖全通且迁移版本 = head → 200，否则 503。
- `/health/degraded` → 返回软依赖明细；同时打 `service_degraded{service, dependency}=1`，恢复后归 0 并告警。
- **Redis 不可用时 inventory-service 必须继续接单**——这正是 §5.4 fail-open 能生效的前提。v3 的"Redis 停 → ready 503"会让这条设计永远无法执行。

**唯一的例外**：`inventory-service` 启动后到**首次结构校验完成**之前 ready=503（防的是"表不存在"而不是"Redis 不可用"）。投影是否就绪不属于 ready，用 `projection_ready` 指标表达。

---

## 3. 业务流程

### 3.1 四个动作的定义

| 动作 | 触发方 | 执行方 | **通道** | 幂等键 | 语义 |
|---|---|---|---|---|---|
| **创建 create** | Client | order-service | HTTP `POST /api/v1/orders` | `X-Idempotency-Key` | 落单，`CREATED`，库存未定 |
| **预占 reserve** | order-service（经 outbox） | inventory-service | **MQ `order.created`（唯一通道）** | `order_no` | `available-N / reserved+N` |
| **释放 release** | order-service / 补偿器 | inventory-service | HTTP（**D3 已定：同步**） | `reservation_id` | `reserved-N / available+N` |
| **结算 settle** | order-service | inventory-service | HTTP（同步） | `reservation_id` | `reserved-N / sold+N` |

**预占为什么只能走 MQ**：它是流量入口的第一个重操作，同步调用会把下单 RT 绑到库存服务上，削峰失效；且同步+异步双通道会让幂等必须同时覆盖两条路径，"哪条先到"决定结果，是双写歧义的主要来源。

### 3.2 主路径时序

```mermaid
sequenceDiagram
    participant C as Client
    participant O as order-service
    participant Q as RabbitMQ
    participant I as inventory-service
    participant M as MySQL
    participant R as Redis

    C->>O: POST /api/v1/orders (Idempotency-Key)
    O->>M: TX① orders(CREATED) + items + outbox(order.created)
    O-->>C: 201 + order_no + state=CREATED（库存结果异步，轮询）
    Note over O,Q: publisher 三段式：短事务 claim → 事务外 publish+confirm → 短事务写 SENT
    O->>Q: publish order.created
    Q->>I: inventory.order-created

    I->>R: gate.lua（只读，Key 缺失即 fail-open）
    Note over I,R: 否决 → MySQL 复核；Key 缺失/超时 → 直接走 MySQL
    I->>M: TX② reservation(RESERVED)+items<br/>N 条 UPDATE inventory(available-N, reserved+N)<br/>逐条断言 affected=1<br/>+ processed_messages + outbox(stock.reserved)
    I->>Q: ack（COMMIT 之后）
    I->>R: HINCRBY（best-effort，可丢）
    Note over I,Q: inventory publisher
    I->>Q: publish stock.reserved
    Q->>O: order.stock-result
    O->>M: orders CREATED → RESERVED

    C->>O: POST /orders/{no}/pay（桩）
    O->>M: RESERVED → PAYING（写 pay_deadline=now+90s）
    Note over O: PAYING 期间：拒绝普通取消(409)、beat 不扫超时释放
    O->>M: PAYING → PAID
    O->>I: POST /internal/reservations/{no}/settle
    I->>M: TX③ RESERVED→CONFIRMED；reserved-N, sold+N
    I-->>O: 200 {state:CONFIRMED, idempotent:false}
```

**关于 201 而非 202**：订单资源确实已创建，`201` 语义正确；"库存未定"由响应体 `state=CREATED` 与 `poll` 字段表达。

### 3.3 取消、超时与**迟到预占**（要求 4）

三种场景**全部收敛到同一个动作**：`RESERVED → RELEASED`，差异只记录在 `release_reason`。

| 场景 | 触发方 | Order 变化 | Reservation 变化 | `release_reason` | 备注 |
|---|---|---|---|---|---|
| **用户取消** | 用户 | `RESERVED → CANCELLED` | `RESERVED → RELEASED` | `USER_CANCEL` | `PAYING` 期间被拒绝，见 §3.5 |
| **超时未支付** | order beat（主）/ inventory beat（兜底） | `RESERVED → CANCELLED` | `RESERVED → RELEASED` | `TIMEOUT` | 兜底阈值 = `expire_at + 300s` |
| **迟到预占** | order 消费端 | 保持终态不变 | `RESERVED → RELEASED` | `LATE_RESERVATION` | 见下 |
| 兜底补偿 | inventory beat | 不动 order | `RESERVED → RELEASED` | `COMPENSATION` | 仅 patch order 侧漏单 |

**为什么合并 `EXPIRED`**：两者对库存的效果完全一致（`reserved-N / available+N`），区别只在"为什么"。用 `state` 表达"已归还"、用 `reason` 表达"原因"，能让"活跃预占 = `state='RESERVED'`"这类不变式保持单值，不必每次写 `IN ('RELEASED','EXPIRED')`——v3 正是因为在三处写了不同的集合，才出现了口径漂移。

**迟到预占为什么要显式回收**：retry 链最坏把消息推迟约 6 分钟，订单 15 分钟超时。两者叠加后"订单已关单、预占才成功"是**正常时序下的必然事件**。不主动回收时，唯一能救它的是 `expire_at` 兜底扫描，而它只覆盖"订单未支付"，一旦订单被人工改状态就是永久泄漏。

### 3.4 settle / release 为什么仍是同步 HTTP

| 维度 | 预占 | 释放 / 结算 |
|---|---|---|
| 在链路中的位置 | 流量入口，每秒数千次 | 已持有库存后的收尾，每秒数十次 |
| 调用方是否需要立即结果 | 否（经 `stock.result` 回流） | **是**（支付回调要立刻知道能否置 `PAID`） |
| 失败后的语义 | 消息重投 | 调用方重试（条件更新 + 幂等返回码，§8.4） |

统一的是"**预占通道**"，不是"所有库存操作"。

### 3.5 支付与取消的竞争（要求 6）

**v3 的缺陷**：`RESERVED → PAID` 一步跳。支付回调在路上时，用户点取消（`RESERVED → CANCELLED` + release）或 beat 扫到超时（同样 release）都能同时成功，结果是**钱已扣、货已还**。反过来若支付先成功、settle 后到，而 release 已把 reservation 置 `RELEASED`，settle 的 `WHERE state='RESERVED'` 会失败 → 用户付了钱但订单永远没有库存扣减。

**v3.1 方案：引入 `PAYING` 作为互斥区。**

```
RESERVED --pay()--> PAYING   （同时写 pay_deadline = now + 90s）
PAYING --回调成功--> PAID
PAYING --回调失败--> RESERVED（payment=FAILED，可重试支付）
PAYING --pay_deadline 到期--> 查支付网关（桩：视为 FAILED）--> RESERVED
```

**`PAYING` 期间的两条禁令**：

| 操作 | 结果 | 理由 |
|---|---|---|
| 用户取消 | **409 `PAYMENT_IN_PROGRESS`** | 状态机无 `PAYING → CANCELLED` 边；用户可等 ≤90s 后重试 |
| 超时释放（order beat） | **跳过**（扫描条件 `state IN ('CREATED','RESERVED')`，不含 `PAYING`） | 同上 |
| 库存侧兜底释放 | **不会触发**（阈值 `expire_at + 300s` > `pay_deadline` 90s） | 见下 |

**为什么库存侧兜底不会误伤 `PAYING`**：`pay_deadline = 90s`，兜底宽限 `300s`，`90 < 300` 保证"支付进行中"这个窗口必然在兜底生效前结束。**这两个数字是一组约束，改一个必须重算另一个**（写进 T21 验收 ④）。

**PAYING 超时为什么不能直接回 RESERVED**：真实场景下"回调没来"不等于"没付款"。桩实现里可以直接判失败；**生产实现必须先查支付网关的订单状态**，确认未支付才能回 `RESERVED`。这一条标为**实现期注意**，不属本次范围。

---

## 4. 库存一致性核心设计

### 4.1 四张表（inventory-service 独占）

```sql
inventory(
  sku_id    CHAR(32) PRIMARY KEY,
  total     INT NOT NULL,
  available INT NOT NULL,
  reserved  INT NOT NULL,
  sold      INT NOT NULL,
  version   BIGINT NOT NULL DEFAULT 0,
  CHECK (available >= 0 AND reserved >= 0 AND sold >= 0),
  CHECK (available + reserved + sold = total)          -- 不变式 ①
)

stock_reservation(
  reservation_id CHAR(32) PRIMARY KEY,
  order_no       VARCHAR(32) NOT NULL,
  state          ENUM('RESERVED','CONFIRMED','RELEASED','REJECTED') NOT NULL,
  release_reason ENUM('USER_CANCEL','TIMEOUT','LATE_RESERVATION','COMPENSATION') NULL,
  reject_reason  VARCHAR(64) NULL,                     -- 'INSUFFICIENT:{sku_id}'
  amount_total   INT NOT NULL,
  created_at     DATETIME(3) NOT NULL,
  updated_at     DATETIME(3) NOT NULL,
  expire_at      DATETIME(3) NOT NULL,
  UNIQUE KEY uk_order (order_no),
  KEY idx_state_expire (state, expire_at)
)

stock_reservation_item(
  reservation_id CHAR(32),
  sku_id         CHAR(32),
  qty            INT NOT NULL,
  PRIMARY KEY (reservation_id, sku_id)
)

outbox(                                                -- 与业务同事务写入
  id             BIGINT AUTO_INCREMENT PRIMARY KEY,
  event_id       CHAR(32) NOT NULL UNIQUE,             -- 写库时预生成，重发不变
  aggregate_type VARCHAR(32) NOT NULL,
  aggregate_id   CHAR(32) NOT NULL,
  event_type     VARCHAR(64) NOT NULL,
  payload        JSON NOT NULL,
  status         ENUM('PENDING','IN_FLIGHT','SENT','FAILED') NOT NULL DEFAULT 'PENDING',
  attempts       INT NOT NULL DEFAULT 0,
  next_retry_at  DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),   -- ★ 要求 3：禁止 NULL
  locked_at      DATETIME(3) NULL,                                    -- lease 起点
  created_at     DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  sent_at        DATETIME(3) NULL,
  KEY idx_claim (status, next_retry_at),
  KEY idx_lease (status, locked_at)
)
```

**`next_retry_at` 必须 `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`**（要求 3）：
- 若允许 NULL，`next_retry_at <= NOW(3)` 求值为 **UNKNOWN** → claim 查询永远选不中 → **每一条新事件都永远不会被投递**，且不报错、不告警（pending 数一直涨，但"看起来只是慢"）。
- 这是 SQL 三值逻辑最经典的坑，也是 outbox 模式最常见的线上事故。
- 同时禁止任何 `UPDATE` 把它置 NULL，并在 T15 验收里加一条启动自检。

**`state` 由 5 态降为 4 态**：删除 `EXPIRED`（合并进 `RELEASED` + `release_reason`，§3.3）。`REJECTED` 是"创建即终态"，不由 `RESERVED` 迁移而来。

### 4.2 预占：单事务（要求 1、12）

```sql
-- TX②（inventory_db 内，全部成功或全部回滚）
-- 语句 0：消息幂等（首语句）
INSERT IGNORE INTO processed_messages(message_id, consumer) VALUES (:mid, 'inventory.order-created');
-- affected = 0 → 重复消息 → ROLLBACK → ack

-- 语句 1-2：预占单与明细
INSERT INTO stock_reservation(reservation_id, order_no, state, amount_total, expire_at)
VALUES (:rid, :order_no, 'RESERVED', :total_qty, NOW(3) + INTERVAL 15 MINUTE);
INSERT INTO stock_reservation_item VALUES (:rid, :sku, :qty), ...;   -- 共 M 行

-- 语句 3..M+2：按 sku_id **升序**逐条执行，每条都必须断言 affected == 1
UPDATE inventory
   SET available = available - :qty,
       reserved  = reserved  + :qty,
       version   = version   + 1
 WHERE sku_id = :sku AND available >= :qty;
-- affected == 0 → 立即 ROLLBACK 整个事务 → 转 TX②b
-- affected  > 1 → 不可能（主键更新），若出现立即 ROLLBACK + 告警 ALERT_PRIMARY_KEY_BROKEN

-- 语句 M+3：事件（同事务，不丢）
INSERT INTO outbox(event_id, aggregate_type, aggregate_id, event_type, payload, status)
VALUES (:eid, 'reservation', :rid, 'stock.reserved', :json, 'PENDING');
COMMIT;
```

**要求 12 的落地：不是"任一影响 0 行"，而是"每一条都必须恰好影响 1 行"。**
- 判据是 `affected == 1`，不是 `affected != 0`。`affected > 1` 意味着主键被破坏，属于数据事故，必须单独告警而不是当成"库存足够"继续。
- **UPDATE 语句数必须等于 `stock_reservation_item` 的行数**。少一条就是"某个 SKU 忘了扣"，多一条就是"扣了不该扣的"。实现上由 `for item in items_sorted: assert affected == 1` 保证，并在单测里断言 `len(items_sorted) == update_count`。
- 任一条不满足 → **立即 `ROLLBACK`**（不是继续循环、不是部分提交）。

**TX②b（拒绝留痕，独立事务，不碰 `inventory`）**

```sql
INSERT IGNORE INTO processed_messages(...);
INSERT INTO stock_reservation(state='REJECTED', reject_reason='INSUFFICIENT:'||:sku, ...);
INSERT INTO stock_reservation_item(...);
INSERT INTO outbox(event_type='stock.rejected', ...);
COMMIT;
```

**为什么拒绝要单独一个事务**：主事务必须整体回滚（否则 `inventory` 已被部分修改）。拒绝留痕不修改任何数量字段，可以在回滚后单独写，因此不会破坏不变式 ①。

**死锁处理**：捕获 MySQL `1213 / 1205` → 按原顺序重试 1 次（同批次 SKU 顺序一致，重试成功率极高）→ 仍失败则抛可重试异常，由 MQ retry 链接管（§7）。

**闸门位置**：在 TX② 之前。闸门只读、只否决、不写任何 Key，因此"闸门通过但事务失败"没有任何副作用需要清理。

### 4.3 释放：DB 条件更新是唯一幂等锚点（要求 5、12）

**v2 的故障链**（保留说明，这是本设计存在的理由）：

```
v2 顺序：release.lua（EXISTS + DEL）→ 然后 UPDATE DB
  崩溃点：Lua 已归还并删 marker，DB 事务未提交
  重试：  Lua 见 EXISTS=0 → 返回"幂等成功" → 直接 return，根本不碰 DB
  结果：  reservation 仍 RESERVED，Redis 已把货还回去
  再叠加：超时释放扫到该 RESERVED → 再归还一次 →  ★ 库存虚增 2N
```

**v3.1 实现**

```sql
-- TX③release（单事务）
UPDATE stock_reservation
   SET state = 'RELEASED', release_reason = :reason, updated_at = NOW(3)
 WHERE reservation_id = :rid AND state = 'RESERVED';
-- affected = 0 → 见下表（返回语义），且 **绝不写 Redis**

-- affected = 1 时继续：数量取自 item 表（不取调用方参数）
-- 共 M 行，逐条断言 affected == 1，任一不满足 → ROLLBACK
UPDATE inventory SET reserved = reserved - :qty, available = available + :qty, version = version + 1
 WHERE sku_id = :sku;
-- ... 共 M 条，按 sku_id 升序

INSERT INTO outbox(event_type='stock.released', ...);   -- 仅非 order 发起的释放
COMMIT;

-- commit 之后（best-effort，失败不重试）
HINCRBY inv:stock:{sku} available +qty / reserved -qty
```

**返回语义决策表（要求 5）**

| 调用前的 `state` | HTTP | 响应体 | 是否写库存 | 是否写 Redis |
|---|---|---|---|---|
| `RESERVED` | **200** | `{state:"RELEASED", idempotent:false}` | 是（本次） | 是 |
| `RELEASED` | **200** | `{state:"RELEASED", idempotent:true}` | 否 | **否** |
| `CONFIRMED` | **409** | `{code:"ALREADY_CONFIRMED"}` | 否 | **否** |
| `REJECTED` | **200** | `{state:"REJECTED", idempotent:true}` | 否 | 否 |
| 不存在 | **404** | `{code:"RESERVATION_NOT_FOUND"}` | 否 | 否 |

**`CONFIRMED` 为什么必须拒绝而不是幂等成功**：`CONFIRMED` 意味着钱已收、货已售出（`sold += N`）。把这次 release 当成功会诱使调用方认为"库存已归还"，而实际上什么都没发生——**静默的语义不一致比明确的 409 危险得多**。

**`RELEASED` 为什么可以幂等成功**：重复释放的目标状态已达成，返回 200 让调用方（尤其是重试逻辑与补偿器）无需区分"我第一次成功"和"上一次已经成功"。

**崩溃点穷举**

| # | 发生前 | 故障点 | MySQL | Redis 投影 | 恢复 | 最终状态 |
|---|---|---|---|---|---|---|
| 1 | `RESERVED` | 进入事务前崩溃 | 未变 | 未变 | 调用方重试 | 仍 `RESERVED`，重试成功 |
| 2 | `RESERVED` | 事务中崩溃 | 回滚 | 未变 | 自动 | 同上 |
| **3** | `RESERVED` | **COMMIT 成功、写投影前崩溃** | `RELEASED`，avail=A+N | 旧值（偏小） | 哨兵 5s 内 `DEL` + 重建 | **收敛，不虚增** |
| 4 | `RESERVED` | 投影写成功后崩溃 | — | 已更新 | — | 完全一致 |
| 5 | 已 `RELEASED` | 第 2..5 次调用 | affected=0 | **不写** | — | 不虚增（幂等） |
| 6 | `RESERVED` | settle 与 release 并发 | 条件更新互斥 | 只有胜者写 | — | 无双写 |

**为什么第 3 行安全**：Redis 落后于 MySQL 只会让闸门**保守**（少卖），哨兵 5s 内修正。**"Redis 领先于 MySQL"（多卖）在这套顺序下不可能产生**——没有 commit 就没有写。

### 4.4 结算（要求 5、12）

```sql
UPDATE stock_reservation SET state='CONFIRMED', updated_at=NOW(3)
 WHERE reservation_id=:rid AND state='RESERVED';
-- affected = 0 → 见下表

-- 逐条断言 affected == 1
UPDATE inventory SET reserved = reserved - :qty, sold = sold + :qty, version = version + 1
 WHERE sku_id = :sku;

INSERT INTO outbox(event_type='stock.confirmed', ...);  COMMIT;
-- 投影：HINCRBY reserved -qty / sold +qty
```

**返回语义决策表（要求 5）**

| 调用前的 `state` | HTTP | 响应体 | 说明 |
|---|---|---|---|
| `RESERVED` | **200** | `{state:"CONFIRMED", idempotent:false}` | 首次结算 |
| **`CONFIRMED`** | **200** | `{state:"CONFIRMED", idempotent:true}` | **幂等成功**：目标状态已达成 |
| `RELEASED` | **409** | `{code:"ALREADY_RELEASED"}` | 货已归还，不能再结算 |
| `REJECTED` | **409** | `{code:"RESERVATION_REJECTED"}` | 从未占用 |
| 不存在 | **404** | `{code:"RESERVATION_NOT_FOUND"}` | — |

**`CONFIRMED` 幂等成功为什么安全**：`state` 与 `inventory` 在同一事务里变更，`state='CONFIRMED'` 存在 ⇒ `reserved-N / sold+N` 已生效 ⇒ 重复返回成功不会让 `sold` 多算。这也是把两者放进同一事务（§2.1）换来的直接收益——**幂等性不需要额外机制，它是不变式的推论**。

### 4.5 Redis 投影同步契约

| 动作 | 事务内（权威） | 事务提交后（投影，best-effort） | 投影失败的后果 |
|---|---|---|---|
| reserve | `available-N, reserved+N` | `HINCRBY available -N` / `HINCRBY reserved +N` | 闸门偏紧或偏松 → 5s 哨兵重建 |
| release | `reserved-N, available+N` | `HINCRBY reserved -N` / `HINCRBY available +N` | 同上 |
| settle | `reserved-N, sold+N` | `HINCRBY reserved -N` / `HINCRBY sold +N` | 同上 |

**三条投影纪律**：
1. **只允许相对增量，禁止绝对赋值**。`HINCRBY` 满足交换律，并发事务即使乱序投影，最终值仍正确；`HSET available=<mysql值>` 会被乱序覆盖成错值。
2. **投影失败绝不重试**。提交后崩溃与重试的双重不确定性会导致**双计**，而"少计"可以由重建修正。两害相权，选可修的那个。
3. **投影只有一个入口文件** `app/services/stock_projection.py`。`grep -rn "HINCRBY" services/` 只允许命中它。

**闸门 `gate.lua`（只读，绝不写；不读 `inv:drift`）**

```lua
-- KEYS = inv:stock:{sku} ...   ARGV = qty ...
-- 返回 1=通过  0=不足  -1=投影缺失（调用方 fail-open）
for i, k in ipairs(KEYS) do
  local av = redis.call('HGET', k, 'available')
  if not av then return -1 end                 -- ★ Key 缺失即旁路，见 §5.4
  if tonumber(av) < tonumber(ARGV[i]) then return 0 end
end
return 1
```

### 4.6 补偿器（4 条）

| 扫描条件 | 判定 | 动作 | 幂等保证 |
|---|---|---|---|
| `state='RESERVED' AND expire_at < now() - 300s` | 超时未释放（兜底） | release(`reason=TIMEOUT`) | `WHERE state='RESERVED'` |
| `state='RESERVED'` 且订单已 `PAID` 超 5min | 结算丢失 | 重试 settle | settle 幂等（§4.4） |
| 投影漂移（`Redis.available != MySQL.available`） | 投影陈旧 | `DEL` + 重建（§5.4） | 覆盖式 |
| `outbox` 未投递超 5min | publisher 卡住 | **不处理，只告警**（§11） | — |

**兜底为什么是 `expire_at + 300s` 而不是 `expire_at`**：主路径是 order 侧 beat（它知道 `PAYING` 状态，会跳过）。库存侧的兜底只用于 patch"order 侧漏单"，必须比主路径宽松，否则会在 `PAYING`（≤90s）期间误伤正在支付的订单（§3.5）。**300s > 90s 是一组硬约束。**

### 4.7 超时计时源

- 订单侧：`orders.expire_at`（下单 = now + 15min），beat 每 10s 扫 `state IN ('CREATED','RESERVED') AND expire_at < now()`。**`PAYING` 不在扫描范围**。
- 支付侧：`orders.pay_deadline`（进入 `PAYING` = now + 90s），beat 每 10s 扫 `state='PAYING' AND pay_deadline < now()` → 查网关 → `RESERVED` 或 `PAID`。
- 库存侧：`stock_reservation.expire_at`，由 §4.6 第一条兜底。
- **不引入 `order:expire` ZSET**：与 DB 扫描是两套并行机制，Redis 丢数据即漏单，且每次状态变化都要维护 ZSET。

### 4.8 失败场景穷举（要求 7）

不变式：**① `available + reserved + sold = total`** ｜ **③ `reserved == Σ(state='RESERVED' 的 item.qty)`**

| # | 发生前状态 | 故障点 | ① | ③ | 恢复动作 | 最终状态 |
|---|---|---|---|---|---|---|
| 1 | — | 下单 TX① 失败 | ✓ | ✓ | 返回 5xx，无副作用 | 无订单 |
| 2 | 订单 `CREATED`，outbox PENDING | publisher 未运行 / **`next_retry_at` 为 NULL** | ✓ | ✓ | v3.1 已用 `DEFAULT CURRENT_TIMESTAMP(3)` 消除；启动自检 `WHERE next_retry_at IS NULL` 必须为 0 | 事件正常投递 |
| 3 | 同一条消息投 5 次 | `processed_messages` 冲突 | ✓ | ✓ | 直接 ack | 只预占 1 次 |
| 4 | 投影陈旧（偏小） | 闸门误判不足 | ✓ | ✓ | MySQL 复核 → 够则继续 + `DEL` 重建 | 预占成功 |
| 5 | 确实不足 | 闸门否决 + 复核不足 | ✓ | ✓ | TX②b 写 `REJECTED` 留痕 | 订单 `REJECTED`，库存未动 |
| 6 | — | TX② 任一 UPDATE `affected != 1` | ✓ | ✓ | **立即整体 ROLLBACK** → TX②b | 同上 |
| 7 | TX② 已 commit | **ack 前 kill -9** | ✓ | ✓ | 消息重投 → `processed_messages` 冲突 → ack | 不重复扣减 |
| 8 | TX② 已 commit | 投影写失败 | ✓ | ✓ | 哨兵 `DEL` + 重建 | Redis 收敛 |
| 9 | — | 死锁 1213 | ✓ | ✓ | 重试 1 次 → 仍失败进 retry 链 | 最终成功或 DLQ |
| 10 | `RESERVED` | release 连续调用 5 次 | ✓ | ✓ | 只有第 1 次 affected=1 | 只归还 1 次 |
| 11 | `RESERVED` | settle 与 release 并发 | ✓ | ✓ | 条件更新互斥 | 只有一个生效 |
| 12 | 订单 `CANCELLED` | 迟到 `stock.reserved` 到达 | ✓ | ✓ | 消费端主动 release(`LATE_RESERVATION`) | 库存归还 |
| 13 | `PAYING` | 用户点取消 | ✓ | ✓ | 409 拒绝，状态不变 | 仍 `PAYING` → 支付后 `PAID` |
| 14 | `PAYING` | order beat 扫到 `expire_at` 过期 | ✓ | ✓ | 扫描不含 `PAYING`，跳过 | 不误释放 |
| 15 | `PAYING` 超 90s | 支付无终态 | ✓ | ✓ | 查网关 → `RESERVED`（或 `PAID`） | 收敛，后续正常超时关单 |
| 16 | — | 毒消息 4 次 | ✓ | ✓ | 进 DLQ + 订单超时关单兜底 | `CANCELLED` |
| 17 | — | Redis 整库丢失 | ✓ | ✓ | 闸门 fail-open，MySQL 裁决 | 业务不受影响，重建恢复 |
| 18 | `RESERVED` | MySQL 不可用 | ✓ | ✓ | commit 失败 → 不 ack → 消息重投 | 恢复后成功 |

**结论**：18 行里 ① 和 ③ 全部成立。原因不是"处理周全"，而是 §2.1 的结构性保证——每一条改数量的语句都与状态迁移同事务，任何崩溃点要么全生效要么全不生效。

---

## 5. 数据源与重建

### 5.1 唯一权威

| 数据 | 权威源 | Redis 角色 | 允许 Redis 反向写 MySQL 吗 |
|---|---|---|---|
| 库存数量 | **MySQL `inventory`** | 只读投影（可丢弃） | **绝对禁止** |
| 预占状态 | **MySQL `stock_reservation`** | 不投影（v2 的 `inv:resv:*` marker 已删除） | — |
| 订单状态 | **MySQL `orders`** | 无 | — |
| 下单幂等 | MySQL `idempotency_keys` | 加速层（可丢） | 允许（缓存可丢） |

**一句话**：**Redis 可以随时 `FLUSHALL`，业务必须照常正确；MySQL 不行。**

### 5.2 三条不变式

```
① available + reserved + sold = total                      （逐 sku，CHECK 强制）
② Redis.available == MySQL.available                        （投影一致，允许 ≤5s 滞后）
③ reserved == Σ(qty) FROM stock_reservation_item
              JOIN stock_reservation ON ... WHERE state='RESERVED'
```

三条全部成立才算一致，**这就是 T22 对账的全部逻辑**。①③ 是硬约束（失败即数据事故，告警），② 是软约束（失败只影响削峰，自动重建）。

### 5.3 重建规则与失败恢复（要求 11）

**正常流程**

```
rebuild(sku_ids):
  1. 读 MySQL：SELECT sku_id, available, reserved, sold, version
  2. pipeline HSET inv:stock:{sku} available/reserved/sold + version
  3. 写后重读 version：变了 → 重建期间有新事务提交 → 重做（最多 3 次）
  4. 不读 Redis 旧值参与计算，直接覆盖（覆盖式，非合并式）
  5. 成功后 SREM inv:drift {sku}
  6. 记录 drift 差值，打 stock_rebuild_drift_total
```

**`version` 必须覆盖所有库存修改操作（要求 11 后半）**：只要有一条改 `inventory` 的语句不增 `version`，第 3 步的"写后校验"就会误判为"没有并发提交"，从而把一个刚扣掉的 `-N` 覆盖回去。

强制规则（`inventory` 只允许通过 `app/repositories/inventory.py` 修改）：

```bash
# T07 验收：两条命令的输出数字必须相等
grep -rc "UPDATE inventory" services/inventory-service/app/ | awk -F: '{s+=$2} END{print s}'
grep -rc "version = version + 1" services/inventory-service/app/ | awk -F: '{s+=$2} END{print s}'
```

覆盖范围明确包含：`reserve`、`release`、`settle`、**补货（restock）**、**初始化/导入**、**任何运维修数脚本**。

**失败恢复策略（要求 11 前半）**

| 失败层级 | 表现 | 动作 | 业务影响 |
|---|---|---|---|
| 单次写失败 | Redis 报错/超时 | 指数退避重试，最多 **3 轮**；期间该 SKU 的 Key 保持**已删除**状态 | 无（闸门 fail-open） |
| 3 轮仍失败 | 该 SKU 无法投影 | **不删除 `inv:drift` 成员**，打 `stock_rebuild_failed_total`，等下一哨兵周期（5s）再试 | 无，但该 SKU 失去削峰 |
| Redis 整体不可用 | 连接失败 | 哨兵**跳过本轮**（不累积告警风暴），`projection_ready=0`；恢复后触发一次全量重建 | 无 |
| 全量重建超时 | SKU 数过多 | **分批**（每批 500），失败批留下继续，已完成批 `SREM` | 无 |
| Redis 恢复 | 重新可连 | 一次性全量重建（`inv:drift` 全量 + `SCAN inv:stock:*` 比对），完成后 `projection_ready=1` | 恢复削峰 |

**核心不变量**：**重建失败永远不影响业务正确性**，因为 MySQL 是唯一权威、闸门 fail-open。重建只影响"削峰效果"与"读路径新鲜度"。这也是 §2.5 里 Redis 只能算软依赖的原因——如果重建失败会让业务挂掉，它就必须是硬依赖，而这是本设计明确要避免的。

**人工入口**：`POST /internal/inventory/rebuild`（`?sku=` 单个 / `?all=true` 全量 / 默认只处理 `inv:drift`）。

**Redis 持久化定位**：AOF 仅用于"重启后少重建"，**不作为数据保障**。本计划不承诺 Redis 数据不丢。

### 5.4 闸门 fail-open 与漂移哨兵（要求 8）

| Redis 状态 | 闸门返回 | 业务影响 | 正确性 |
|---|---|---|---|
| 正常 | 1 / 0 | 削峰生效 | 不受影响 |
| Key 缺失（含被哨兵删除） | **-1 → 放行** | 该 SKU 无削峰 | 不受影响 |
| 全库丢失 / 宕机 / 超时 | 跳过闸门 | 全部压力打到 MySQL | 不受影响 |
| 投影陈旧偏小 | 0 → **MySQL 复核** | 少量请求多一次 SELECT | 不受影响 |

**哨兵如何让闸门"旁路"一个漂移的 SKU（要求 8 的正面回答）**

v3 说"`inv:drift` 里的 SKU 闸门临时旁路"，但脚本里根本没有 `SISMEMBER`——描述与实现脱节。v3.1 不需要往脚本里加判断，**用"删 Key"实现旁路**：

```
哨兵每 5s：
  比对 Redis.available 与 MySQL.available
  若 Redis.available < MySQL.available        （投影偏小 → 会误拒）
     → DEL inv:stock:{sku}                     ★ 删除即旁路
     → SADD inv:drift {sku}                    （待重建队列）
     → 打 stock_projection_drift_total
  重建成功后 SREM inv:drift {sku}
```

- `DEL` 之后，`gate.lua` 的 `HGET` 返回 nil → 返回 `-1` → 调用方 fail-open 走 MySQL → **旁路自然成立，脚本零改动，也没有额外一次 `SISMEMBER` 往返**。
- `inv:drift` 只是**待重建队列**，闸门不读它。这样"集合内容"与"闸门行为"解耦，不会出现"加了成员但忘了改脚本"的漂移。
- 若 `Redis.available > MySQL.available`（投影偏大 → 会误放行）：不需要特殊处理，因为放行后 MySQL 守卫会拦；但同样 `DEL` + 重建，让读路径尽快恢复准确。

**为什么允许误拒而不允许误放**：误拒是可用性损失（有货卖不出），有上限（≤5s）、可观测、可重试；误放是正确性损失（超卖），无上限、不可接受。**这是本设计唯一接受的权衡。**

**哨兵本身的成本**：1000 SKU 全量比对 ≈ 1 次 `SELECT` + 1 次 pipeline `HGET`（< 100ms），5s 一轮可接受。SKU 数超过 10 万时改为按 `version` 增量扫描（只比对 `version` 变化的 SKU），留作优化项不属本次范围。

---

## 6. Outbox 可靠性与 confirm / ack 时序

### 6.1 承诺的准确表述（要求 1）

| 语义 | 是否承诺 | 说明 |
|---|---|---|
| 已提交事务的事件不丢 | **承诺** | outbox 与业务同事务 |
| **只要 broker 最终可达，事件最终必被投递** | **承诺** | publisher 对**所有非 `SENT`** 状态持续重试，无次数上限 |
| 至少一次投递 | **承诺** | 崩溃、confirm 超时都会导致重发 |
| 同聚合根内顺序 | **弱承诺** | 单 publisher + 单队列有序；扩容后不保证 |
| **恰好一次投递** | **不承诺** | broker 与网络无法保证 |
| 业务结果恰好一次 | **承诺** | 由 `processed_messages` 唯一约束保证 |

**v3 的矛盾**：一边承诺"事件不丢、最终被投递"，一边写"超 10 次置 `FAILED` 并告警"——而 `FAILED` 不再被 claim，等于**在第 11 次失败时单方面毁约**。

**v3.1 的修正**：把"重试次数"和"投递承诺"解耦。
- 次数只决定**重试频率**，不决定**是否放弃**。
- 越多次失败 → 间隔越长（避免无意义重试打爆 broker），但**永不停止**。
- 唯一能让事件停止重试的是 `SENT`（成功）或人工显式标记（运维操作，需记录原因）。

### 6.2 生产侧：三段式，事务内零网络 IO（要求 2、3）

**铁律：先 `publish` + `confirm`，再写 `SENT`；绝不先写 `SENT` 再发布。**

```
── 阶段 1：短事务（零网络 IO）──────────────────────────────
BEGIN
  -- lease 回收：上一轮若有进程崩溃留下的 IN_FLIGHT
  UPDATE outbox SET status='PENDING', locked_at=NULL
   WHERE status='IN_FLIGHT' AND locked_at < NOW(3) - INTERVAL 30 SECOND;

  SELECT id, event_id, event_type, payload FROM outbox
   WHERE status IN ('PENDING','FAILED') AND next_retry_at <= NOW(3)
   ORDER BY id LIMIT 50 FOR UPDATE SKIP LOCKED;

  UPDATE outbox SET status='IN_FLIGHT', locked_at=NOW(3) WHERE id IN (...);
COMMIT                                            -- ★ 事务立即结束

── 阶段 2：事务外（网络 IO，可慢、可重试）──────────────────
for row in rows:
    publish(exchange, routing_key, body=payload,
            message_id=row.event_id, delivery_mode=2)
ok = await channel.wait_for_confirms(timeout=5s)

── 阶段 3：短事务（零网络 IO）──────────────────────────────
BEGIN
  if ok: UPDATE outbox SET status='SENT', sent_at=NOW(3) WHERE id IN (...);
  else : UPDATE outbox SET status = CASE WHEN attempts+1 >= 10 THEN 'FAILED' ELSE 'PENDING' END,
                           attempts = attempts + 1,
                           next_retry_at = NOW(3) + INTERVAL CASE
                               WHEN attempts+1 >= 10 THEN 60 ELSE LEAST(1 << attempts, 60) END SECOND,
                           locked_at = NULL
          WHERE id IN (...);
COMMIT
```

**为什么必须拆三段**：v3 把 `wait_for_confirms(5s)` 放在事务里，持锁时间 = broker 的 RT。broker 抖动时事务从 2ms 变成 5s，`FOR UPDATE` 的行锁与连接池占用同步放大——**这是"事务内不做网络 IO"这条原则的第二次违反**（第一次是 §2.3 的跨服务调用）。

**`IN_FLIGHT` + `locked_at` 的作用**：阶段 1 已提交，阶段 2 崩溃时行停在 `IN_FLIGHT`，无人能再领取。靠 lease（30s）过期回收，比"回滚整个事务"更耐崩溃（v3 在 commit 后崩溃时行状态虽回滚为 PENDING，但**消息可能已发出**，两者都会重发，效果等价，但 v3 的持锁问题无法解决）。

**崩溃点表**

| 崩溃点 | 消息是否已入队 | outbox 状态 | 恢复动作 | 结果 |
|---|---|---|---|---|
| 阶段 1 之前 | 否 | `PENDING` | 下一轮领取 | 不丢不重 |
| 阶段 1 后、publish 前 | 否 | `IN_FLIGHT` | lease 30s 过期 → `PENDING` | 不丢不重（延迟 ≤30s） |
| publish 后、confirm 前 | **可能已入队** | `IN_FLIGHT` | lease 过期 → 重发 | **不丢，会重** |
| confirm 后、阶段 3 前 | 是 | `IN_FLIGHT` | lease 过期 → 重发 | 不丢，会重 |
| 阶段 3 后、COMMIT 前 | 是 | `IN_FLIGHT`（回滚） | lease 过期 → 重发 | 不丢，会重 |

**结论：任何崩溃点都不丢，只会重。** 重复由 `event_id` + 消费端幂等吸收（§6.3、T17）。

**`SKIP LOCKED` 的作用**：即使将来误开两个 publisher，也不会重复领取同一批行（虽仍会重复投递不同批次，所以 D4 仍是单副本）。

### 6.3 消费侧：先 COMMIT 再 ack；失败先 ROLLBACK 再重试（要求 10）

**正常路径铁律：先 `COMMIT`，再 `ack`。**

```
channel.basic_qos(prefetch_count=50)          # auto_ack=False
on_message(msg):
  BEGIN
    INSERT IGNORE INTO processed_messages(message_id, consumer) VALUES (?, ?);
    if affected == 0: ROLLBACK; basic_ack(); return            # 重复消息
    <业务写 + outbox 写>
  COMMIT
  basic_ack(delivery_tag)                                       # ★ commit 之后
```

| 崩溃点 | 业务是否已提交 | 消息状态 | 重投后 | 结果 |
|---|---|---|---|---|
| commit 前 | 否（回滚） | unacked → 重回队列 | 重新处理 | 不丢，不重 |
| commit 后、ack 前 | 是 | unacked → 重回队列 | `processed_messages` 冲突 → 直接 ack | **不丢，不重** |

**失败路径铁律（要求 10）：先 `ROLLBACK`，再 publish 重试，最后 ack。**

```
catch e:
  ROLLBACK                     # ★★ 必须是第一句，释放行锁与连接
  session.close()              # 归还连接到池（确保事务真的结束）
  try:
      publish(retry_queue, headers={'x-retry-count': n+1}, message_id=msg_id)
      await channel.wait_for_confirms(timeout=5s)
      basic_ack()              # 重试副本已持久化，原消息可删
  except (ChannelError, Timeout):
      basic_nack(requeue=True) # 见 §7.5：不确定=未入队，保留原消息
```

**为什么 `ROLLBACK` 必须是第一句**：如果事务未回滚就直接 publish + ack，会有两种死法：
1. **静默丢业务**：若 `processed_messages` 的行被以任何方式提交（ORM 的隐式 flush、连接复用时残留事务），重投时 `INSERT IGNORE` 冲突 → 直接 ack → **业务代码永远不会执行**，而消息已被确认删除。这是最危险的一种，因为日志上什么都看不到。
2. **持锁做网络 IO**：事务开着，行锁与连接都不释放，同时阻塞重试发布——把 §2.3 的禁令又违反一次。

**顺序不可交换**：`publish → ack` 会丢（publish 失败但已 ack）；`ack → publish` 更会丢。唯一安全的是 `ROLLBACK → publish+confirm → ack`。

### 6.4 Outbox 状态语义与监控（要求 1、14）

| 状态 | 含义 | 终态 | publisher 是否领取 | 计入未投递监控 | 是否告警 |
|---|---|---|---|---|---|
| `PENDING` | 待投递，正常退避 `min(2^n,60)s` | 否 | **是** | **是** | 积压超阈值告警 |
| `IN_FLIGHT` | 已被领取，正在发布（lease 30s） | 否 | 否（lease 过期后回收） | **是** | lease 长期未回收告警 |
| `FAILED` | 重试 ≥10 次，降级为**固定 60s 低频重试** | **否** | **是**（低频） | **是** | **必告警**（需人工关注） |
| `SENT` | 已 confirm | **是** | 否 | 否 | 否 |

**铁律：唯一终态是 `SENT`。`FAILED` 不是"放弃"，是"降频 + 告警"。**

监控指标（要求 14）：

```promql
outbox_unsent_gauge{service}              # COUNT(*) WHERE status <> 'SENT'  ← 覆盖 PENDING/IN_FLIGHT/FAILED
outbox_failed_gauge{service}              # COUNT(*) WHERE status = 'FAILED'
outbox_oldest_unsent_age_seconds{service} # NOW() - MIN(created_at) WHERE status <> 'SENT'
outbox_publish_duplicate_total{service}   # 重发次数（"至少一次"的诚实体现，不是错误）
```

**为什么不能用 `outbox_pending_gauge`（只数 `PENDING`）**：状态一旦变成 `FAILED`，该行就从面板上消失——**越严重越不可见**，与监控目的正好相反。`outbox_unsent_gauge` 按 `status <> 'SENT'` 统计，任何未成功投递的事件都不会漏。

**告警组合**（写进 T25）：
- `outbox_unsent_gauge > 1000` 持续 5min → 投递链路异常
- `outbox_failed_gauge > 0` 持续 10min → 需要人工介入（broker 拒收、payload 非法、路由错）
- `outbox_oldest_unsent_age_seconds > 600` → **最灵敏的一条**：能发现"积压数量不大但卡了很久"的情况，而数量阈值永远发现不了

### 6.5 实现要点：每服务一个 outbox、一个 publisher

`order-service` 与 `inventory-service` **各自**在自己的库里有一张 `outbox`，**各自**跑一个 publisher 协程。理由是硬性的——一个 publisher 无法原子地读两个库。

```
shared/outbox.py     —— 通用实现：claim(事务) → publish(事务外) → confirm → markSent(事务)
shared/topology.py   —— exchange / queue / binding 声明
order-service/app/workers/publisher.py      1 个（发 order.created）
inventory-service/app/workers/publisher.py  1 个（发 stock.reserved / rejected / released / confirmed）
```

- `event_id` 在**写库时**生成（UUID4），重发必须复用同一个——否则消费端幂等锚点失效。
- **启动自检**：publisher 启动时执行 `SELECT COUNT(*) FROM outbox WHERE next_retry_at IS NULL`，非 0 立即告警（要求 3 的运行时兜底）。
- **为什么 inventory 也必须有 outbox**：v2 在消费事务外直接 publish，DB 提交成功 + 发布失败 → 订单永久 `CREATED`，全靠人工发现。

**评审 checklist（写进 PR 模板）**：
> 任何 `await publish(...)` 只要不在 outbox 事务覆盖范围内，就必须能回答"它失败了，谁负责重发"。答不上来就是消息丢失点。

---

## 7. RabbitMQ 拓扑与重试

### 7.1 对象与参数（两条对称 retry 链）

| 对象 | 名称 | 类型 | 关键参数 |
|---|---|---|---|
| Exchange | `order.events` | topic, durable | — |
| Exchange | `order.dlx` | direct, durable | 死信总入口 |
| Queue | `inventory.order-created` | durable | `x-dead-letter-exchange=order.dlx`，rk=`inventory.order-created.dlq` |
| Queue | `order.stock-result` | durable | `x-dead-letter-exchange=order.dlx`，rk=`order.stock-result.dlq` |
| Retry Q1 | `inventory.order-created.retry.10s` | durable | `x-message-ttl=10000`，DLX→`order.events`，rk=`order.created` |
| Retry Q2 | `inventory.order-created.retry.60s` | durable | `x-message-ttl=60000`，同上 |
| Retry Q3 | `inventory.order-created.retry.300s` | durable | `x-message-ttl=300000`，同上 |
| Retry Q1' | `order.stock-result.retry.10s` | durable | `x-message-ttl=10000`，DLX→`order.events`，rk=`order.stock-result` |
| Retry Q2' | `order.stock-result.retry.60s` | durable | `x-message-ttl=60000`，同上 |
| Retry Q3' | `order.stock-result.retry.300s` | durable | `x-message-ttl=300000`，同上 |
| DLQ | `inventory.order-created.dlq` | durable | 无 TTL，无消费者（落库 + 人工重放） |
| DLQ | `order.stock-result.dlq` | durable | 同上 |

**Binding**：
- `inventory.order-created` ← `order.events` rk=`order.created`
- `order.stock-result` ← `order.events` rk=`stock.reserved` / `stock.rejected` / `stock.released` / `stock.confirmed`

**为什么必须两条链**：v2/v3 只给 `order.created` 配了 retry。`stock.result` 消费失败时 `nack(requeue=False)` 直接进 DLX → 订单永远停在 `CREATED`，只能等 15 分钟超时关单，而库存其实已预占成功，白占 15 分钟。

### 7.2 逐跳流转

```
首次消费失败（n=0，无 x-retry-count）
  → publish 到 retry.10s，header: x-retry-count=1, x-last-error="..."
  → 该队列无消费者，静置 10s
  → TTL 到期 → DLX(order.events) → rk=原 rk → 重回原队列

第 2 次失败（x-retry-count=1） → retry.60s，x-retry-count=2 → 60s 后回原队列
第 3 次失败（x-retry-count=2） → retry.300s，x-retry-count=3 → 300s 后回原队列
第 4 次失败（x-retry-count=3 已用尽） → 不再进 retry，直投 order.dlx → 对应 DLQ
  → 落 dead_letters 表（payload + 全量 header）→ 人工/工具重放
```

退避序列：`10s → 60s → 300s → DLQ`（4 次处理机会，累计约 6 分钟）。

### 7.3 必须遵守的 5 条规则

1. **不要用 `requeue=True` 做业务重试**。毒消息会被立即重投形成死循环并打满 CPU。业务重试统一走 retry 队列。（唯一的 `requeue=True` 例外见 §7.5：**投递失败**时保留原消息，这是 MQ 层重试而非业务重试，且受 `x-route-attempts` 上限约束。）
2. **重试队列不设消费者**。靠 TTL 到期自动死信回原队列——这是"延时"的实现，不是"堆积"。
3. **用队列级 TTL，不用消息级 TTL**。消息级 `expiration` 会让队头未过期消息阻塞后面的短 TTL 消息。
4. **重试计数用自定义 header `x-retry-count`**，不依赖 `x-death`（多次 DLX 后结构复杂且实现相关）。
5. **原队列必须声明 `x-dead-letter-*`**，否则 nack 的消息直接消失。最容易漏的配置。

### 7.4 与「削峰」的关系

- **限流在入口**：nginx `limit_req` 挡突发（429 是预期响应，见 §10.2）。
- **削峰在异步段**：下单只写库 + outbox（快），预占经 MQ 消费，消费者按自身吞吐消费，**不反压下单接口**。
- **预占结果不回流到 HTTP 请求**：`stock.reserved` 回到 `order.stock-result`，订单自己推进；客户端轮询。
- **绝不出现"HTTP 请求等 MQ 消费完成"**。

### 7.5 retry 发布的 confirm 不确定处理（要求 9）

**v3 的缺陷**：`confirm 失败 → basic_nack(requeue=False) → DLX → DLQ`。但 `confirm` 失败有多种成因，被混为一谈：

| confirm 结果 | retry 副本是否确定存在 | v3 的处理 | v3 的后果 |
|---|---|---|---|
| 成功 | 确定存在 | ack | 正确 |
| **明确 nack**（broker 拒收） | 确定**不存在** | `nack(requeue=False)` → DLQ | 消息进 DLQ，但业务本来可以重试 → **过早放弃** |
| **超时 / channel 异常** | **不确定** | `nack(requeue=False)` → DLQ | **retry 副本可能已在队列里** → 原消息又进 DLQ → 假死信；人工重放即二次处理，且污染 DLQ 统计 |

**v3.1 决策表**

| confirm 结果 | retry 副本 | 原消息动作 | 理由 |
|---|---|---|---|
| 成功 | 确定存在 | **`basic_ack()`** | 安全，标准路径 |
| 明确 nack | 确定不存在 | **`basic_nack(requeue=True)`** + `x-route-attempts+1` | 保留原消息，重走 handler；这是"投递层重试"，不是业务重试 |
| 超时 / channel 异常 | **不确定** | **`basic_nack(requeue=True)`** + `x-route-attempts+1` | **保守地按"未入队"处理**：宁可产生重复 retry 副本（由消费幂等吸收），也绝不丢 |
| `x-route-attempts >= 3` | 不确定 | **`basic_nack(requeue=False)`** → DLQ | 收口，防热循环；DLQ 记录含 `x-route-attempts` 与 `event_id`，重放前先查 `processed_messages` |

**为什么"超时"要选"未入队"而不是"已入队"**：
- 选"已入队"（ack）→ 若实际没入队，**消息丢失**，违反"不丢"承诺。
- 选"未入队"（requeue）→ 若实际已入队，产生**重复 retry 副本** → 消费端 `processed_messages` 拦截 → 无害。
- **两害相权，只能选不会丢的那个。** 重复是可观测、可自愈的；丢失是静默的。

**热循环收口**：`x-route-attempts` 与 `x-retry-count` 是**两个不同的计数**——前者数"投递失败"，后者数"业务失败"。混用会让业务重试次数被投递故障消耗掉。两者独立递增，各自有上限（业务 4 次进 DLQ，投递 3 次进 DLQ）。

**DLQ 说明**：`x-route-attempts >= 3` 的消息进 DLQ 时，retry 副本**可能存在也可能不存在**。因此 `dead_letters` 表必须记录 `event_id` / `message_id`，**人工重放前先查 `processed_messages`**，否则重放会造成一次多余的重复处理（虽业务幂等，但会污染 DLQ 的"待处理"语义）。

---

## 8. 状态机

### 8.1 三段状态分离

**Order（order-service 独占）—— 8 态（新增 `PAYING`）**

| 状态 | 含义 | 允许迁移到 |
|---|---|---|
| `CREATED` | 已落单，库存未定 | `RESERVED` / `REJECTED` / `CANCELLED` |
| `RESERVED` | 库存已预占，待支付 | **`PAYING`** / `CANCELLED` |
| **`PAYING`** | **支付进行中（互斥区）** | `PAID` / `RESERVED`（支付失败或超时） |
| `PAID` | 已支付 | `FULFILLED` |
| `FULFILLED` | 已发货 | `COMPLETED` |
| `COMPLETED` | 终态 | — |
| `CANCELLED` | 终态（取消/超时） | — |
| `REJECTED` | 终态（库存不足） | — |

**`PAYING` 没有到 `CANCELLED` 的边**，这是本次修订最关键的约束：支付进行中不允许取消。

**Reservation（inventory-service 独占）—— 4 态（删除 `EXPIRED`）**

| 状态 | 含义 | 允许迁移到 | 进入方式 |
|---|---|---|---|
| `RESERVED` | 占用有效 | `CONFIRMED` / `RELEASED` | 预占成功 |
| `CONFIRMED` | 已结算，永久售出 | — | settle |
| `RELEASED` | 已归还 | — | release（含取消/超时/迟到/补偿） |
| `REJECTED` | 从未占用成功 | — | 创建即终态 |

**`RELEASED` 的四种来源**由 `release_reason` 区分，不再用状态区分（§3.3）。

**Payment（order-service 内嵌，桩）**：`UNPAID / PAYING / PAID / FAILED / REFUNDED`。

**`uk_order` 的语义**：一个订单只有一次预占尝试（**D9 已定：不允许二次预占**）。`REJECTED` 是终态，用户需重新下单（新 `order_no`）。`UNIQUE(order_no)` 同时充当"重复消息"的第二道防线。

### 8.2 联动矩阵

| 触发 | Order | Reservation | Payment | 由谁执行 |
|---|---|---|---|---|
| 下单 | `CREATED` | **不存在**（预占异步） | `UNPAID` | order TX① |
| 预占成功 | `CREATED→RESERVED` | `RESERVED` | `UNPAID` | 消费 `stock.reserved` |
| 预占不足 | `CREATED→REJECTED` | `REJECTED` | `UNPAID` | 消费 `stock.rejected` |
| 发起支付 | `RESERVED→PAYING` | `RESERVED`（不变） | `PAYING` | order（写 `pay_deadline`） |
| 支付成功 | `PAYING→PAID` | `RESERVED→CONFIRMED` | `PAID` | order → settle |
| 支付失败 | `PAYING→RESERVED` | `RESERVED`（不变） | `FAILED` | order（可重试支付） |
| 支付超时 | `PAYING→RESERVED` | `RESERVED`（不变） | `FAILED` | beat（查网关后） |
| 用户取消 | `→CANCELLED` | `RESERVED→RELEASED`（`USER_CANCEL`） | `UNPAID` | order → release |
| 超时未支付 | `RESERVED→CANCELLED` | `RESERVED→RELEASED`（`TIMEOUT`） | `UNPAID` | beat → release |
| 迟到预占 | 保持终态 | `RESERVED→RELEASED`（`LATE_RESERVATION`） | 不变 | order 消费端反调 release |
| 发货 | `PAID→FULFILLED` | `CONFIRMED` | `PAID` | order |

**注意"发起支付"行**：`PAYING` 状态下 Reservation 保持 `RESERVED` 且**不延长 `expire_at`**。靠 `pay_deadline(90s)` < 兜底宽限(300s) 保证不被误释放（§3.5）。

### 8.3 非法迁移与迟到消息

**禁止的组合（单测必须逐条覆盖）**：
- `PAYING → CANCELLED`（支付中取消）
- `PAYING` 期间 reservation 被 `RELEASED`
- `RELEASED` 的 reservation 被 `settle`（应答 409，不迁移）
- `CONFIRMED` 的 reservation 被 `release`（应答 409，不迁移）
- `REJECTED` 订单出现 `PAID`
- `CREATED` 订单直接到 `FULFILLED`（跳过 `RESERVED`/`PAYING`/`PAID`）
- `CANCELLED` 订单被 `settle`

**迟到消息的唯一合法处理**

```
收到 stock.reserved，但订单 ∈ {CANCELLED, REJECTED, COMPLETED}：
  1. 订单状态不变（终态不可逆）
  2. 立即调 release(reservation, reason=LATE_RESERVATION)
  3. 打 late_reservation_released_total
  4. ack

收到 stock.rejected，但订单 ∈ {CANCELLED}：
  1. 订单状态不变
  2. ack（未占用，无需释放）
```

### 8.4 幂等返回语义汇总（要求 5）

**内部接口统一用 HTTP 语义表达"重复"与"冲突"的区别**：

| 情形 | HTTP | `idempotent` 字段 | 调用方应如何处理 |
|---|---|---|---|
| 首次成功 | 200 | `false` | 推进后续流程 |
| 重复调用，目标状态已达成 | **200** | `true` | **视为成功**，推进后续流程 |
| 重复调用，但目标状态与本次相反 | **409** | — | 记录冲突，按当前 `state` 修正本地判断 |
| 资源不存在 | 404 | — | 视为"未预占"，无库存可释放 |

| 接口 | 幂等成功（200） | 冲突（409） |
|---|---|---|
| `POST .../settle` | 已 `CONFIRMED` | 已 `RELEASED` / `REJECTED` |
| `POST .../release` | 已 `RELEASED` / `REJECTED` | **已 `CONFIRMED`** |

**调用方（order-service）必须正确处理 409**：不能重试（重试无用），必须按返回体里的 `state` 修正自己的判断——例如 settle 返回 `ALREADY_RELEASED` 说明这条订单的库存已被归还，订单应从 `PAID` 直接进异常队列等人工处理，而不是无限重试 settle。

---

## 9. 部署拓扑

**所有阶段都只有 1 个 MySQL / 1 个 Redis / 1 个 RabbitMQ。**

| 阶段 | 新增容器 | 累计 | 验收命令与期望值 |
|---|---|---|---|
| P0（T01） | mysql, redis, rabbitmq, user-service | **4** | `docker compose config --services \| wc -l` → `4` |
| P1（T06/T07） | product-service, inventory-service | **6** | → `6` |
| P2（T13） | order-service | **7** | → `7` |
| P3（T21） | celery-worker, celery-beat | **9** | → `9` |
| P5（T24/T25） | nginx, prometheus, grafana | **12** | → `12` |

**最终 P5 拓扑**

```
mysql            mysql:8.0            1 实例 4 库（users/products/inventory/orders）
redis            redis:7-alpine       6379，AOF on（仅为减少重建，非数据保障）
rabbitmq         3.13-management      5672；15672 仅绑 127.0.0.1
user-service     :8001
product-service  :8002
inventory-service:8003                + 1 个 outbox publisher 协程
order-service    :8004                + 1 个 outbox publisher 协程
celery-worker    -Q order,inventory   超时关单 / 支付超时 / 结算重试 / 投影重建 / 对账
celery-beat      单副本               仅触发，不执行业务
nginx            :80                  /api/v1 路由 + limit_req
prometheus       :9090
grafana          :3000
```

**为什么 1 实例 4 库**：4 个实例带来 4 份配置、4 份健康检查、4 个端口、4 倍内存；单实例 4 库已能验证"服务不共享表"的边界（独立 DB 账号 + 权限隔离）。生产拆分只需改连接串（每服务独立 `DATABASE_URL`），**代码零改动**——T01 保证。

**健康检查端口约定**（§2.5）：`/health/live`、`/health/ready`（只看硬依赖）、`/health/degraded`（软依赖明细）。docker-compose 的 `healthcheck` 指向 `ready`，因此 **Redis 挂掉不会让容器被标 unhealthy、不会阻断启动顺序**。

---

## 10. 压测方案

### 10.1 明确删除的承诺

- ❌ 「5k QPS / P99 < 200ms」作为验收硬指标。
- ❌ 「单机 Compose 可达 5k」的推断。
- ❌ 「flash_sale 成功 100、失败 100」——异步预占下无法对应任何 HTTP 状态码。

### 10.2 响应口径

**先明确：v3.1 的下单接口不因库存返回 409。** 库存裁决发生在 MQ 消费者里，HTTP 层早已返回 201。继续用 409 当业务判据，是在用同步预占的残留口径衡量异步链路。

| 类别 | 触发条件 | 计入错误率 | 判定标准 |
|---|---|---|---|
| **成功** | 201（下单）/ 200（查询、支付） | 否 | — |
| **业务拒绝（预期）** | 订单终态 = `REJECTED` | **否** | 数量 = `max(0, 下单数 − 库存件数)` |
| **幂等回放（预期）** | 相同 `Idempotency-Key` 重放，返回同 `order_no` | 否 | `orders` 行数不随重放增长 |
| **支付进行中（预期）** | 409 `PAYMENT_IN_PROGRESS`（取消请求） | 否 | 单独统计，不设阈值 |
| **限流（预期）** | 429 | **否**，单独统计 | 只记录占比 |
| **非预期业务拒绝** | 秒杀场景**之外**出现 409 / 422 | **是**（`unexpected_4xx`） | **必须 = 0** |
| **系统错误** | 5xx、连接错误、读写超时 | **是**（`5xx_rate`） | < 0.1% |

**Locust 必须显式分类**（默认 `status_code >= 400` 一律记 failure，会把 429/预期 409 算成错误）：

```python
with self.client.post("/api/v1/orders", json=..., catch_response=True) as resp:
    if resp.status_code in (200, 201):
        resp.success()
    elif resp.status_code == 429:
        resp.success()                       # 限流是预期，单独计数
    else:
        resp.failure(f"unexpected {resp.status_code}")
```

**业务结果不看 HTTP，看订单终态**：压测后静置 60s，`GROUP BY state` 统计。这是异步链路的唯一正确口径。

### 10.3 通过判据与场景

| 判据 | 阈值 | 口径 |
|---|---|---|
| 超卖数量 | **必须 = 0** | 逐 SKU `sold + reserved <= total` 且不变式 ① 成立 |
| 不变式 ③ 差异 | **必须 = 0** | 静置 60s 后 `reserved == Σ(RESERVED 的 item.qty)` |
| `unexpected_4xx` | **必须 = 0** | 排除秒杀预期拒绝、幂等回放、`PAYMENT_IN_PROGRESS` |
| `5xx_rate` | < 0.1% | 仅系统错误 |
| 订单终态收敛 | **必须 100%** | 静置 60s 后无 `CREATED` **且无 `PAYING`** 残留 |
| outbox 未投递 | **必须 = 0** | 静置 60s 后两服务 `status <> 'SENT'` 均为 0（§6.4） |
| 消息丢失 | **必须 = 0** | DLQ 无新增，或新增全部落 `dead_letters` 且可查 |

**观测指标（记录，不设门槛）**：QPS、P50/P95/P99、错误分布、DB 连接池占用、Redis 命令延迟、MQ 队列深度、消费滞后、`outbox_oldest_unsent_age_seconds`。

**可复现要求**：报告必须写明 ① 硬件 ② `ulimit -n` 与 Docker 资源限制 ③ Locust 参数 ④ 数据规模 ⑤ 被测端点与 payload 样例。

**场景表**

| 场景 | 占比 | 行为 | 观察重点 |
|---|---|---|---|
| browse | 60% | `GET /products`、`GET /products/{id}` | 读路径延迟、闸门命中率 |
| create-order | 35% | 下单（不同 SKU） | 写路径 TPS、outbox 积压、订单终态分布 |
| flash-sale | 5% | 固定 1 个 SKU，库存 100 | **超卖=0**、`RESERVED=100`、`REJECTED=其余`、无 `CREATED`/`PAYING` 残留 |

**分层基线**：先 100 并发拿本机基线，再逐步加压观察拐点；报告呈现"拐点在哪、瓶颈是什么"，而非"达标与否"。

---

## 11. Celery 与 Outbox Publisher 的职责划分

| 组件 | 只做什么 | 绝不做什么 | 实例数 |
|---|---|---|---|
| **Outbox Publisher** | 本服务 outbox → broker 投递（含退避，**无次数上限**） | 不做业务判断、不扫订单、不扫 reservation | **每服务 1 个**（D4 已定） |
| **Celery Worker** | 超时关单、**支付超时收敛**、结算重试、投影重建与对账、DLQ 重放 | **不发布 outbox 事件** | 1 个容器，`-Q order,inventory` |
| **Celery Beat** | 只负责定时触发 | 不执行业务 | 1 个（单副本） |

**删除项**：`replay_outbox`（并入 publisher 退避）、`order:expire` ZSET（并入索引扫描）。

**监控必须按服务打标签**：`outbox_unsent_gauge{service="order"}` 与 `{service="inventory"}` 是两个独立告警，合并会掩盖其中一个卡死。

**兜底原则**：publisher 卡住时由告警介入，**不让 Celery 抢着干**——同类职责只能有一个 owner，两个写者用 `SKIP LOCKED` 互抢批次会让重试策略不可推理。

---

## 12. 阶段划分与验收门

### P0 基座｜T01–T05
- **入口**：无
- **出口门**：`docker compose config --services | wc -l` = **4**；原 31 个用例在 MySQL 上全绿；审计 P0（SEC-01/02/03、BUG-01）关闭；**健康检查分级正确：Redis 停 → `ready`=200 且 `degraded`=true；MySQL 停 → `ready`=503**
- **禁止越界**：不写任何库存/订单业务代码

### P1 库存服务（不含 MQ）｜T06–T12
- **入口**：P0 通过
- **出口门**：**真实 MySQL（testcontainers）** 下 200 并发抢 100 件 → `RESERVED=100`、`REJECTED=100`、`available=0`、不变式 ①③ 全成立；release 重复 5 次只归还 1 次；settle 重复调用返回 200 `idempotent:true`；`grep -rn "HINCRBY" services/` 只命中 `stock_projection.py`
- **禁止越界**：不接 MQ、不写订单代码、**不开任何 HTTP 预占端点**

### P2 订单与异步链路｜T13–T19
- **入口**：P1 通过
- **出口门**：下单 → 预占 → 订单 `RESERVED` 全链路打通；同一 `event_id` 投 5 次只处理 1 次；两服务 outbox 均能"杀进程后补发"；`SELECT COUNT(*) WHERE next_retry_at IS NULL` = 0；订单状态机非法迁移全部拒绝（含 `PAYING→CANCELLED`）
- **禁止越界**：不做对账、不做 DLQ 人工工具

### P3 可靠性｜T20–T22
- **入口**：P2 通过
- **出口门**：毒消息 4 次后进 DLQ 并可重放；两条 retry 链均验证；**retry 发布的 confirm 超时不影响原消息去向**（§7.5）；超时订单 60s 内关单且库存归还；`PAYING` 超 90s 自动收敛；三方对账差异 = 0
- **禁止越界**：不做压测、不做监控面板

### P4 一致性验证｜T23
- **入口**：P3 通过
- **出口门**：10 条故障注入全过
- **禁止越界**：不做交付优化

### P5 交付｜T24–T27
- **入口**：P4 通过
- **出口门**：`docker compose config --services | wc -l` = **12**；网关可用；监控出数且 `outbox_unsent_gauge` 覆盖全部非 SENT；压测满足 §10.3 七条判据；CI 全绿
- **禁止越界**：无

---

## 13. 任务清单（27 项，结构不变）

> 记号：`[新]` 新增 / `[改]` 改造 / `[复]` 复制模板

### P0 基座

#### T01 MySQL 单容器四库 + Compose 重排
- **依赖**：无
- **文件**：`docker-compose.yml`[改]、`infrastructure/mysql/init/{01-databases,02-grants}.sql`[新]、`.env.example`[改]、`Makefile`[改]
- **原理**：1 个 `mysql:8.0`，init 建 4 库 + 4 个最小权限账号；删 5 个 PG 实例与 payments/delivery 空服务；RabbitMQ 15672 改绑 `127.0.0.1`（SEC-08）；`restart: unless-stopped` + 统一 bridge 网络。
- **验收**：`docker compose config --services | wc -l` = **4** 且无 postgres；`show databases` 见 4 库；`mysql -u inv_user -e "use users_db"` 被拒。

#### T02 user-service 迁移 MySQL
- **依赖**：T01
- **文件**：`services/user-service/{pyproject.toml,app/models.py,app/config.py,alembic.ini,Dockerfile}`[改]、`alembic/versions/0001_*.py`[改]、`tests/conftest.py`[改]
- **原理**：`postgresql.UUID` → `sa.Uuid(as_uuid=True)`，MySQL 渲染 `CHAR(32)`，Python 侧仍是 `uuid.UUID`，`dependencies.py:68` 无需改；conftest 镜像换 `mysql:8.0`。
- **验收**：`alembic upgrade head` 后 `show create table users` 含 `id char(32)` + `ix_users_email UNIQUE`；`pytest` **31 用例全绿**。

#### T03 shared 公共库骨架
- **依赖**：无（与 T01/T02 并行）
- **文件**：`shared/{db,security,exceptions,logging,health,metrics,config}.py`[新]、`shared/__init__.py`[新]
- **原理**：`decode_token(token, expected_type)` 修 SEC-02；领域异常 + 统一 handler 修 ARCH-01；`X-Request-ID` 修 OPS-02；**live/ready/degraded 三级健康**（§2.5）修 BUG-07 与要求 7；消灭双份 `get_db` 修 ARCH-02。
- **验收**：`import shared.*` 全通过；`decode_token` 拒绝 `type=refresh`；`health` 模块支持按 `hard/soft` 声明依赖，软依赖失败时 `ready` 仍 200。

#### T04 user-service 接入 shared + 审计 P0 修复
- **依赖**：T02、T03
- **文件**：`app/{main,dependencies,config}.py`[改]、`app/services/{auth,user}.py`[改]、`app/repositories/user.py`[改]、`app/routers/users.py`[改]、`tests/`[改]
- **原理**：SEC-01 补鉴权、SEC-02 校验 type、SEC-03 弱密钥拒绝启动、BUG-01 捕获 `IntegrityError`、BUG-02 包 `ValueError`、SEC-04 CORS 白名单。
- **验收**：匿名 `GET /users/{id}`→401；refresh token 调 `/users/me`→401；并发 20 次同邮箱注册 → 1×201 + 19×409、无 500；`pytest` ≥35 用例全绿。

#### T05 Redis / MQ / 闸门脚本 / 内部鉴权基座
- **依赖**：T03
- **文件**：`shared/redis.py`[新]、`shared/lua.py`[新]、`shared/mq.py`[新]、`shared/internal_auth.py`[新]、`shared/scripts/gate.lua`[新]
- **原理**：lifespan 单例连接池（修 ARCH-04）；`lua.py` 启动 `SCRIPT LOAD` + `EVALSHA` + `NOSCRIPT` 回退；`mq.py` 封装 `publisher_confirms=True` 与手动 ack；`gate.lua` **只读且不读 `inv:drift`**（§4.5）。
- **验收**：
  ① 连续 100 次调用仅 1 次 `SCRIPT LOAD`
  ② `grep -E "HSET|HINCRBY|DEL|SET|SADD" gate.lua` **无命中**（闸门确实只读）
  ③ 无 `X-Internal-Token` 的 `/internal/*` → 401
  ④ **Redis 停止 → `/health/ready` 仍 200 且 `/health/degraded` 报 Redis=down；MySQL 停止 → `ready`=503**（要求 7 的直接验证）

### P1 库存服务

#### T06 product-service 骨架与商品模型
- **依赖**：T03
- **文件**：`services/product-service/**`[复]、`app/models.py`[新]（`Product`/`Sku`）、`app/routers/products.py`[新]、`alembic/versions/0001_*.py`[新]
- **原理**：复制 user-service 分层；列表用游标分页避免深翻页。
- **验收**：建表成功；`GET /api/v1/products?limit=20&cursor=` 返回 `next_cursor`；pytest 覆盖创建 + 查询。

#### T07 inventory-service 骨架 + 四张表与不变式
- **依赖**：T03、T05
- **文件**：`services/inventory-service/**`[复]、`app/models.py`[新]、`app/repositories/inventory.py`[新]、`alembic/versions/0001_*.py`[新]、`app/domain/invariant.py`[新]
- **原理**：§4.1 四表；`CHECK(available+reserved+sold=total)`；`uk_order`；`idx_state_expire`；`outbox.next_retry_at NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`。
- **验收**：
  ① `show create table inventory` 含 4 个数量字段与 2 个 CHECK；**`UPDATE inventory SET reserved=reserved+1` 被数据库拒绝**
  ② `show create table outbox` 中 `next_retry_at` 为 `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`
  ③ `INSERT INTO outbox(...)` 不指定 `next_retry_at` → 该行 `SELECT ... WHERE next_retry_at <= NOW(3)` **能被查出**（要求 3 的回归测试）
  ④ **`grep -c "UPDATE inventory"` == `grep -c "version = version + 1"`**（要求 11 的静态校验）
  ⑤ `invariant.assert_ok(sku)` 在人为破坏数据时抛异常

#### T08 预热与重建（DB→Redis 单向 + 失败恢复）
- **依赖**：T07
- **文件**：`app/services/{stock_sync,drift_sentinel}.py`[新]、`app/routers/internal.py`[新]、`app/main.py`[改]
- **原理**：§5.3 覆盖式写入 + `version` 写后校验 + **三级失败恢复**；§5.4 哨兵命中漂移时 **`DEL` Key**（不是改脚本）。
- **验收**：
  ① `POST /internal/inventory/rebuild` 后 `HGETALL inv:stock:{sku}` 与 `SELECT available,reserved,sold` 完全一致；重复执行幂等
  ② 手工改坏 Redis 后 ≤5s：`inv:stock:{sku}` **被删除**、`SISMEMBER inv:drift {sku}` = 1、重建后自动 `SREM` 且 Key 恢复
  ③ **mock 让重建连续失败 3 轮 → `inv:drift` 成员保留、`stock_rebuild_failed_total` +1、下一轮继续尝试、业务接口仍 200**
  ④ **重建未完成时 `/health/ready` 仍 200**（只影响 `projection_ready` 指标，不影响 ready）

#### T09 预占：单事务 + 只读闸门（**真实 MySQL 集成测试**）
- **依赖**：T08
- **文件**：`app/services/{reserve,stock_projection}.py`[新]、`tests/unit/test_gate.py`[新]、**`tests/integration/test_reserve_concurrency.py`[新]**
- **原理**：§4.2 单事务；逐 SKU 升序 UPDATE + 双向守恒更新；**逐条断言 `affected == 1`**；守卫失败整体回滚 → TX②b；`1213/1205` 重试 1 次；闸门在事务前且只读。
- **测试形态（要求 13）**：**并发与事务相关断言必须跑在 testcontainers 拉起的真实 `mysql:8.0` 上，禁止 SQLite / mock session**——行级锁、`CHECK` 约束、死锁检测、`affected rows` 语义在 SQLite 上全部不存在，用它测并发等于没测。并发用 `asyncio.gather` + **每个协程独立连接**（共享连接会串行化，测不出竞争）。
- **验收**：
  ① `available=10` 预占 3 → `available=7, reserved=3`，不变式 ① 成立
  ② 预占 11 → 返回 `INSUFFICIENT`，`available/reserved/sold` **三字段全未变**
  ③ 多 SKU 中第 2 个不足 → **第 1 个也未被扣**（整体回滚），写入 1 行 `REJECTED` + `reject_reason`
  ④ **200 真实并发抢 100 件 → `RESERVED=100`、`REJECTED=100`、`available=0`，无负数、无未处理死锁异常**
  ⑤ 手工删掉 Redis Key → 闸门返回 -1 → **仍然预占成功**（fail-open）
  ⑥ 手工把 Redis 改小 → 闸门否决 → MySQL 复核后**仍然成功**
  ⑦ 断言 `UPDATE` 执行次数 == `len(items)`

#### T10 释放：DB 条件更新为唯一幂等锚点
- **依赖**：T09
- **文件**：`app/services/release.py`[新]、`tests/unit/test_release.py`[新]
- **原理**：§4.3；affected rows 是唯一判据；数量取自 item 表；**affected=0 时绝不写 Redis**；逐条断言 `affected == 1`。
- **验收**（每条必须过）：
  ① 预占 5 后释放 → `available` 回原值、不变式成立、`release_reason` 正确落库
  ② **连续释放 5 次 → 只归还 1 次**，第 2-5 次返回 `200 {idempotent:true}`
  ③ 对 `CONFIRMED` 的预占 release → **409 `ALREADY_CONFIRMED`**，库存不变
  ④ 未预占直接释放 → 404；对 `REJECTED` 释放 → `200 {idempotent:true}`
  ⑤ **mock 让 `stock_projection` 抛异常 → 事务仍提交、`available` 正确**（投影失败不影响业务）
  ⑥ 三种 reason（`USER_CANCEL`/`TIMEOUT`/`LATE_RESERVATION`）均能正确落库并区分查询

#### T11 结算：同构实现 + 幂等返回
- **依赖**：T09
- **文件**：`app/services/settle.py`[新]、`tests/unit/test_settle.py`[新]
- **原理**：§4.4；`WHERE state='RESERVED'` → `CONFIRMED`，`reserved-N / sold+N`。
- **验收**：
  ① `sold` 增加且不变式 ① 成立
  ② **重复 settle → `200 {idempotent:true}`，`sold` 不再增加**
  ③ 对 `RELEASED` settle → **409 `ALREADY_RELEASED`**
  ④ **settle 与 release 并发 100 次 → 恰好一个成功，另一个 409**
  ⑤ 逐条断言 `affected == 1`

#### T12 内部 API + 投影同步 + 失败路径测试
- **依赖**：T10、T11
- **文件**：`app/routers/internal.py`[改]（`GET /reservations/{no}`、`POST /{no}/settle`、`POST /{no}/release`、`POST /inventory/rebuild`，**无 reserve 端点**）、`tests/integration/test_reserve_tx.py`[新]
- **原理**：§3.1 通道定义；§8.4 幂等返回语义；投影只在 commit 后写（§4.5）。
- **验收**：
  ① `grep -n "@router.post" app/routers/internal.py` **不含 reservations 创建**
  ② 四个端点的 200/404/409 组合与 §8.4 决策表逐行一致
  ③ `grep -rn "inv:stock\|inv:drift" services/ | grep -v inventory-service` 无输出
  ④ `grep -rn "HINCRBY" services/` 只命中 `stock_projection.py`
  ⑤ mock 让 outbox insert 失败 → 整个预占回滚、`inventory` 未变

### P2 订单与异步链路

#### T13 order-service 骨架 + 订单模型与状态机（8 态）
- **依赖**：T03
- **文件**：`services/order-service/**`[复]、`app/models.py`[新]（`Order`/`OrderItem`/`Outbox`/`IdempotencyKey`）、`app/domain/state_machine.py`[新]、`alembic/versions/0001_*.py`[新]
- **原理**：§8.1 的 8 态（含 `PAYING`）；`(state, expire_at)` 与 `(state, pay_deadline)` 复合索引；**状态机不含 `PAYING→CANCELLED` 边**。
- **验收**：枚举全部 `(from,to)` 组合：合法 10 条通过、其余全拒绝；**`PAYING→CANCELLED` 必须抛 `InvalidTransition`**；`outbox.next_retry_at` 为 `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`。

#### T14 下单 API + 双层幂等
- **依赖**：T13
- **文件**：`app/routers/orders.py`[新]、`app/services/{order,idempotency}.py`[新]、`tests/integration/test_order_create.py`[新]
- **原理**：Redis `SET NX EX 86400` + DB `idempotency_keys(user_id,key) UNIQUE` 兜底；**事务只写本地三表**；响应 `201 + state=CREATED + poll`。
- **验收**：① 同 key 并发 10 次 → 1×201 + 9 次回放同 `order_no`，`orders` 仅 1 行 ② 删 Redis 后重试仍不重复 ③ 事务回滚 → outbox 无残留 ④ **下单接口在任何情况下都不返回 409**

#### T15 Outbox + 通用 Publisher（三段式）
- **依赖**：T13
- **文件**：`shared/outbox.py`[新]、`app/repositories/outbox.py`[新]、`app/workers/publisher.py`[新]、`app/main.py`[改]
- **原理**：§6.2 三段式（claim 事务 / 事务外 publish+confirm / 标记事务）；lease 30s；§6.4 状态语义；**`next_retry_at` 禁止 NULL**。
- **验收**：
  ① 事务回滚 → 无 outbox
  ② **`publish` 后、标记 SENT 前 kill -9 → lease 30s 过期 → 重发、`event_id` 不变、消费端只处理一次**
  ③ **断言 publisher 的事务内不发任何网络请求**（SQL 事件埋点统计事务时长 < 50ms；broker 端人为延迟 3s 时仍 < 50ms）——要求 2 的直接验证
  ④ **注入连续失败 12 次 → 状态变 `FAILED`，但仍被 claim、仍以 60s 间隔重试，`attempts` 持续增长**
  ⑤ `SELECT COUNT(*) WHERE next_retry_at IS NULL` = 0
  ⑥ `grep -rin "exactly once\|恰好一次" services/ shared/` 无命中（排除根目录文档）

#### T16 MQ 拓扑（两条对称 TTL/DLX 链）
- **依赖**：T05
- **文件**：`shared/topology.py`[新]、`shared/mq.py`[改]、`tests/integration/test_topology.py`[新]
- **原理**：§7.1 全部对象；启动声明幂等；重试队列无消费者。
- **验收**：`rabbitmqctl list_queues name arguments` 见 **2 主队列 + 6 retry + 2 DLQ**，`x-message-ttl` 精确为 10000/60000/300000；重复启动 3 次无 `PRECONDITION_FAILED`。

#### T17 消费幂等基建
- **依赖**：T16
- **文件**：`shared/consumer.py`[新]、各服务 `app/models.py`[改]（`processed_messages`）
- **原理**：§6.3 正常路径；`INSERT IGNORE` 作为事务**首语句**，rowcount=0 即重复 → 回滚 + ack。
- **验收**：① 同 `message_id` 投 5 次 → 业务表 1 行 ② 事务回滚 → `processed_messages` 无残留 ③ **commit 后、ack 前 kill -9 → 重投被幂等拦截、业务不重复**

#### T18 inventory outbox 接入 + 消费者（order.created → 预占）
- **依赖**：T12、T15、T16、T17
- **文件**：`services/inventory-service/app/{repositories/outbox.py,workers/publisher.py,consumers/order_created.py}`[新]、`app/main.py`[改]
- **原理**：`stock.*` 与业务同事务写 outbox；消费者 `prefetch=50`、手动 ack、**不 `requeue=True`**（业务重试）。
- **验收**：
  ① 正常消息 → ack、队列深度归 0、`outbox` 1 行 → 发布后 `SENT`、订单转 `RESERVED`
  ② 库存不足 → `stock.rejected` 经 outbox 投递、订单 `REJECTED`、`inventory` 三字段未变
  ③ **杀 publisher 进程 → outbox 积压；重启 → 全部补发，订单最终 `RESERVED`**
  ④ 同一 `message_id` 重复投递 → 只预占 1 次、只出 1 条 outbox

#### T19 order 消费者：stock.result → 订单推进 + 迟到回收
- **依赖**：T18
- **文件**：`services/order-service/app/consumers/stock_result.py`[新]
- **原理**：§8.2 联动 + §8.3 迟到消息主动 release(`LATE_RESERVATION`)。
- **验收**：① 两分支状态正确 ② **订单已 `CANCELLED` 时收到 `stock.reserved` → 订单不变、调 release 成功、`state=RELEASED` 且 `reason=LATE_RESERVATION`、`available` 回补** ③ 重复消息不触发二次迁移 ④ 迟到释放后不变式 ①③ 均成立

### P3 可靠性

#### T20 重试分级 + DLQ 落库 + 人工重放
- **依赖**：T18
- **文件**：`shared/consumer.py`[改]、`app/consumers/dlq.py`[新]、`app/models.py`[改]（`dead_letters`）、`app/routers/internal.py`[改]（replay）
- **原理**：§7.2 逐跳；§7.5 confirm 三态决策；§6.3 **失败先 `ROLLBACK` 再 publish**；`x-retry-count` 与 `x-route-attempts` 两个独立计数。
- **验收**：
  ① 注入业务异常 → 消息依次出现在 retry.10s/60s/300s，第 4 次进 DLQ
  ② `dead_letters` 1 行且 header 含 `x-retry-count=3`
  ③ replay 后回原队列并成功处理
  ④ **`stock.result` 链同样验证一遍**
  ⑤ **mock 让 retry publish 的 confirm 超时 → 原消息 `requeue=True` 重投，不进 DLQ；重投后业务被 `processed_messages` 拦截（不重复扣减）**（要求 9 的直接验证）
  ⑥ **mock 让业务异常发生 → 断言 catch 块执行了 `ROLLBACK`**（用 SQL 事件监听统计 ROLLBACK 次数，并断言 publish 发生在 ROLLBACK 之后）——要求 10 的直接验证
  ⑦ `x-route-attempts` 达 3 次后进 DLQ，`dead_letters` 记录该字段

#### T21 Celery 职责收敛
- **依赖**：T19、T20
- **文件**：`services/order-service/app/tasks/{celery_app.py,close_expired.py,pay_timeout.py}`[新]、`services/inventory-service/app/tasks/{compensate.py,reconcile_projection.py}`[新]、`docker-compose.yml`[改]
- **原理**：§11 边界；超时关单扫 `state IN ('CREATED','RESERVED')`（**不含 `PAYING`**）；支付超时扫 `PAYING AND pay_deadline < now()`；补偿器按 §4.6 四条且阈值为 `expire_at + 300s`。
- **验收**：
  ① 造超时订单 → `CANCELLED` + reservation `RELEASED(reason=TIMEOUT)` + 库存归还
  ② **造 `PAYING` 且 `pay_deadline` 已过 → 收敛为 `RESERVED`（或 `PAID`），不被关单、不被释放**
  ③ **造 `PAYING` 且 `expire_at` 已过 → 超时关单不触发**（扫描条件不含 `PAYING`）
  ④ **断言 `pay_deadline_max(90s) < 兜底宽限(300s)`，两个值从配置读取**（§3.5 的硬约束）
  ⑤ `grep -rn "replay_outbox\|order:expire\|RESERVING\|EXPIRED" services/ shared/` 无命中
  ⑥ 同一 beat 触发两次不重复关单 ⑦ `docker compose config --services | wc -l` = **9**

#### T22 三方对账
- **依赖**：T21
- **文件**：`services/inventory-service/app/tasks/reconcile.py`[新]、`app/routers/internal.py`[改]、`tests/integration/test_reconcile.py`[新]
- **原理**：§5.2 三条不变式；①③ 硬约束（失败告警），② 软约束（只重建）；修复方向**只能 DB→Redis**。
- **验收**：① 人为 `HSET` 改坏 Redis → 报 1 条差异、修复后归零 ② 正常态差异 = 0 ③ 1000 SKU 对账 < 5s ④ 修复只覆盖 Redis、不改 MySQL（前后快照比对）⑤ 人为破坏 `inventory` 使 ① 不成立 → **报错而非尝试修复**

### P4 一致性验证

#### T23 故障注入 E2E
- **依赖**：T22
- **文件**：`tests/e2e/test_failure_scenarios.py`[新]
- **原理**：`docker compose pause/stop` + mock 注入；每条用例断言一条不变式与一个终态。
- **验收（10 条，全过才进 P5）**：
  1. 停 Redis → 闸门 fail-open，业务正常，**不超卖**，`ready` 仍 200
  2. 停 MySQL → `ready`=503，无静默成功
  3. 预占 commit 后、ack 前 kill -9 → 消息重投、只扣 1 次
  4. `publish` 后、标记 `SENT` 前 kill -9 → lease 过期重发、`event_id` 不变、只消费 1 次
  5. 连续 12 次发布失败 → `FAILED` 仍被重试，事件最终投递（要求 1）
  6. 重复调用 release 5 次 → `available` 只归还 1 次；对 `CONFIRMED` release → 409
  7. 迟到预占：订单先 `CANCELLED`，再投 `stock.reserved` → 自动 release、库存回补
  8. **`PAYING` 期间并发取消 + beat 扫描 → 取消 409、库存不释放**（要求 6）
  9. 停 RabbitMQ → 下单仍成功（outbox 积压）；恢复后全部补发、最终一致
  10. 毒消息 4 次 → 进 DLQ → 订单经超时关单收敛为 `CANCELLED`、库存不泄漏

### P5 交付

#### T24 nginx 网关与 `/api/v1`
- **依赖**：T06、T12、T14
- **文件**：`infrastructure/nginx/nginx.conf`[新]、`docker-compose.yml`[改]
- **原理**：路径路由到四服务；`limit_req_zone` 对 `/orders` 限流；`proxy_next_upstream off` 避免重复下单。
- **验收**：`/api/v1/products` 200；超限返回 429 且 **Locust 不记为失败**（§10.2）；nginx healthy。

#### T25 监控指标与告警（覆盖全部未投递）
- **依赖**：T05、T20、T22
- **文件**：`shared/metrics.py`[改]、`infrastructure/prometheus/{prometheus.yml,alerts.yml}`[新]、`infrastructure/grafana/dashboards/ecommerce.json`[新]、`docker-compose.yml`[改]
- **原理**：§6.4 四个 outbox 指标（**`outbox_unsent_gauge` 按 `status <> 'SENT'`**）+ `stock_reserve_failed_total`、`stock_overflow_total`、`dlq_depth`、`reconcile_diff_total`、`late_reservation_released_total`、`service_degraded{service,dependency}`、`projection_ready`。
- **验收**：
  ① `/metrics` 含全部指标
  ② **造 5 条 `FAILED` + 3 条 `PENDING` → `outbox_unsent_gauge` = 8**（要求 14 的直接验证：`FAILED` 不得从监控消失）
  ③ 单独停 order publisher → **只有 `{service="order"}` 告警**
  ④ 人为造 `outbox_oldest_unsent_age_seconds > 600` → 告警 firing
  ⑤ 停 Redis → `service_degraded{dependency="redis"}`=1，**不触发 `ready` 告警**
  ⑥ `docker compose config --services | wc -l` = **12**

#### T26 Locust 压测与报告
- **依赖**：T24、T14
- **文件**：`tests/load/locustfile.py`[新]、`tests/load/scenarios/{browse,create_order,flash_sale}.py`[新]、`docs/LOAD_TEST.md`[新]
- **原理**：§10 三场景；`catch_response=True` 显式分类；`@events.test_stop` 内静置 60s 后查订单终态分布。
- **验收**：① §10.3 七条判据全过 ② 报告含硬件/参数/曲线/瓶颈 ③ `flash_sale` 200 并发抢 100 件 → `RESERVED=100`、`REJECTED=100`、`unexpected_4xx=0`、**无 `CREATED`/`PAYING` 残留**、`outbox_unsent`=0

#### T27 CI + 文档状态表
- **依赖**：全部
- **文件**：`.github/workflows/ci.yml`[新]、`.dockerignore`[新]、`Makefile`[改]、`README.md`[改]、`PROJECT_AUDIT.md`[改]
- **原理**：CI = `ruff check` + `ruff format --check` + `pytest --cov-fail-under=80`（**含 testcontainers 集成测试**）+ `docker compose build`；README 用 ✅/🚧/⬜ 标注。
- **验收**：PR 触发 CI 全绿；覆盖率降到 79% → 红；README 状态表逐项可与代码对照；CI 中集成测试使用真实 MySQL 容器（非 SQLite）。

---

## 14. 依赖关系与任务顺序

```mermaid
graph TD
  T01 --> T02 --> T04
  T03 --> T04
  T03 --> T05
  T03 --> T06
  T03 --> T13
  T05 --> T07 --> T08 --> T09 --> T10 --> T11
  T10 --> T12
  T11 --> T12
  T12 --> T18
  T13 --> T14 --> T15
  T05 --> T16 --> T17
  T15 --> T18
  T16 --> T18
  T17 --> T18
  T18 --> T19
  T18 --> T20
  T19 --> T21
  T20 --> T21
  T21 --> T22
  T22 --> T23
  T06 --> T24
  T12 --> T24
  T14 --> T24
  T05 --> T25
  T20 --> T25
  T22 --> T25
  T24 --> T26
  T14 --> T26
  T23 --> T27
  T25 --> T27
  T26 --> T27
```

### 14.1 严格顺序（串行主线）

```
P0: T01 → T02 → T03 → T04 → T05
P1: T06 → T07 → T08 → T09 → T10 → T11 → T12
P2: T13 → T14 → T15 → T16 → T17 → T18 → T19
P3: T20 → T21 → T22
P4: T23
P5: T24 → T25 → T26 → T27
```

### 14.2 可并行的安全边界

| 并行组 | 任务 | 前提 |
|---|---|---|
| A | T01→T02 与 T03 并行 | 互不依赖（DB 切换 vs 公共库） |
| B | T06（商品）与 T07 起（库存）并行 | 都依赖 T03/T05 |
| C | T16（MQ 拓扑）可提前到 T14 之后 | 只依赖 T05 |
| D | T24（nginx 配置）可在 T12 后先写 | 不阻塞验证 |

**不可并行**（有共享写入）：T09/T10/T11 共享 `inventory` 表与投影入口；T18/T19 共享状态迁移表；T20 与 T18 共享消费基类。

### 14.3 关键路径

`T01 → T02 → T04 → T05 → T07 → T08 → T09 → T10 → T11 → T12 → T18 → T19 → T21 → T22 → T23 → T27`（16 跳）

---

## 15. 已决策事项（D2–D9 按指定默认值锁定）

| ID | 事项 | **决策** | 影响面 |
|---|---|---|---|
| **D1** | 预占通道 | **纯 MQ，无同步通道**（v3 已关闭） | 删除 HTTP 预占端点 |
| **D2** | 主键类型 | **保留 UUID `CHAR(32)`** | 零业务改动；T02 只需换方言 |
| **D3** | 释放通道 | **同步 HTTP** | §3.1、§3.4、T12 |
| **D4** | Publisher 副本 | **每服务单 Publisher** | §6.5、§11；不可并行组件 |
| **D5** | 内部鉴权 | **共享 Internal Token** | §2.4、T05 |
| **D6** | 预占 TTL | **15 分钟** | §4.2、§4.7、T21 |
| **D7** | 审计范围 | **只修 P0，其余入 Backlog** | T04 |
| **D8** | 漂移哨兵周期 | **5 秒** | §5.4、T08 |
| **D9** | 二次预占 | **不允许**（`REJECTED` 为终态，需重新下单） | §8.1、`uk_order` |

**实现期可调参数（不需再决策，但改动时须同步校验关联约束）**

| 参数 | 默认值 | 与谁耦合 |
|---|---|---|
| `outbox.lease` | 30s | 决定崩溃后补发延迟上限 |
| `outbox.batch` | 50 | 决定单轮吞吐 |
| `outbox.confirm_timeout` | 5s | 超时即"不确定"（§7.5） |
| `outbox.fail_threshold` | 10 次 | 只决定"降频"，不决定"停止"（§6.4） |
| `outbox.failed_interval` | 60s | `FAILED` 状态的重试间隔 |
| `pay_deadline` | **90s** | **必须 < 库存兜底宽限 300s**（§3.5） |
| `reservation.grace` | **300s** | **必须 > `pay_deadline`**（§3.5、T21 验收 ④） |
| `x-route-attempts` 上限 | 3 | 投递失败收口（§7.5） |

---

## 16. 范围外（明确不做）

- 真实支付渠道对接（桩接口）。**注意**：`PAYING` 超时的"查网关"在真实实现里必须调支付方查询接口，桩实现直接判失败（§3.5）。
- Elasticsearch 商品搜索、推荐、评价
- 用户邮箱验证 / 找回密码（审计遗留，列 Backlog）
- 服务网格 / K8s / CDC(Debezium) / 分库分表
- 多租户、国际化、前端
- 消息"恰好一次"语义（明确不承诺，§6.1）

---

## 17. 版本演进对照

### 17.1 v3 → v3.1（本轮 14 项）

| # | v3 位置 | v3 内容 | v3.1 处理 |
|---|---|---|---|
| 1 | §6.1 vs §6.4 | 承诺"最终投递" + "超 10 次置 FAILED"（不再领取） | `FAILED` 重定义为"60s 低频重试 + 告警"，**唯一终态是 `SENT`**；承诺改为"只要 broker 最终可达，必被投递" |
| 2 | §6.2 | `BEGIN ... publish → confirm → UPDATE → COMMIT` | 三段式：短事务 claim(`IN_FLIGHT`+lease) → 事务外 publish+confirm → 短事务写回 |
| 3 | §4.1 | `next_retry_at DATETIME(3)`（可 NULL） | `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)` + 启动自检 + 回归测试 |
| 4 | §4.1 §8.1 | `RELEASED` 与 `EXPIRED` 并存 | 合并为 `RELEASED` + `release_reason`；Reservation 4 态 |
| 5 | §4.3 §4.4 | 重复调用语义两处矛盾 | 两张决策表（§4.3/§4.4）+ 汇总（§8.4） |
| 6 | §8.1 | `RESERVED → PAID` 一步 | 引入 `PAYING` + `pay_deadline`；禁止 `PAYING→CANCELLED`、禁止 `PAYING` 期间释放 |
| 7 | T05 / §5.4 | "Redis 停 → ready 503" 与 fail-open 冲突 | 新增 §2.5 硬/软依赖分级；`ready` 只看 MySQL |
| 8 | §5.4 | "`inv:drift` 内 SKU 闸门旁路"（脚本无此逻辑） | 改为 **哨兵 `DEL` Key**，靠脚本已有的"缺失→-1→fail-open"实现旁路 |
| 9 | §6.3 | confirm 失败 → `nack(requeue=False)` → DLQ | §7.5 三态决策：成功→ack / 明确 nack→requeue / **超时→按未入队 requeue**；`x-route-attempts` 收口 |
| 10 | §6.3 | catch 块直接 publish，无 ROLLBACK | `ROLLBACK → session.close() → publish+confirm → ack` |
| 11 | §5.3 | 未定义重建失败；`version` 覆盖不全 | 三级恢复策略；`version` 覆盖所有改库存语句 + grep 静态校验 |
| 12 | §4.2 | "影响 0 行 → ROLLBACK" | 逐条断言 `affected == 1`；语句数 == item 行数 |
| 13 | T09 | 放在 `tests/unit/` | 拆 unit + integration；**testcontainers 真实 MySQL，200 真实并发**，禁用 SQLite |
| 14 | T25 | `outbox_pending_gauge`（只数 PENDING） | `outbox_unsent_gauge`（`status <> 'SENT'`）+ `oldest_unsent_age` |

### 17.2 v2 → v3（架构变更，保留供追溯）

| v2 位置 | v2 内容 | v3 处理 | 理由 |
|---|---|---|---|
| §4.2 TX1 | `SET reserved = reserved + N` | `available-N` 与 `reserved+N` 同语句 | 与 CHECK 冲突，预占 100% 失败 |
| §4.2 时序 | 事务 → Lua → TX3（三段） | 单事务 | 消除 `RESERVING` 与补偿窗口 |
| §4.2 `if code==0` | Redis 可否决 MySQL 裁决 | 单向闸门，否决必须 MySQL 复核 | 权威源不能是可丢缓存 |
| §4.3 release.lua | `EXISTS`+`DEL` 幂等 | 删除脚本；DB 条件更新为锚点 | 崩溃即虚增 |
| §5.1 | `inv:resv:*` marker | 删除 | marker 幂等不可靠 |
| §7.1 | 1 主 + 3 retry + 1 DLQ | 2 主 + 6 retry + 2 DLQ | `stock.result` 无重试路径 |
| §8.1 | Reservation 6 态 | 4 态（v3 5 态 → v3.1 4 态） | 中间态与重复状态消失 |
| §8.3 | 迟到消息"记日志并 ack" | 主动 release | 否则库存永久泄漏 |
| §9 | "8 个容器"但列 9 项 | 分阶段 4→6→7→9→12 | 三处数字不一致 |
| §10.2 | "5xx<0.1%"+"成功100失败100" | 6 类口径，按订单终态 | 异步后 409 口径失效 |

---

## 18. 下一步

1. **D2–D9 已全部锁定**（§15），无待决策项。若对 §15 表格有异议，请直接指出对应行。
2. 确认后从 **T01** 开始，每任务交付「改动文件清单 + 验收命令 + 实测输出」，出口门不过不进下一阶段。
3. P1 结束时先给「200 真实并发抢 100 件」的 testcontainers 实测输出与三条不变式校验结果，由你决定是否继续 P2。
4. **未开始执行 T01，未修改任何代码**——本文件为纯计划文档。
