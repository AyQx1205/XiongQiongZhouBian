# PLAN.md — 高并发交易系统二次开发计划（v4 单体版）

> 基线：`main@f05db39`（应用代码 550 行，6 个 API，31 个测试）
> 前置：`PROJECT_AUDIT.md`（问题编号沿用）、`PLAN_REVIEW.md`（v3.1 自查报告）
> 版本：**v4.1｜2026-12-02｜修正 v4 的 7 项执行层缺陷，架构与核心设计不变**
> v3.4（2024 行 / 27 任务 / 4 服务）被本文件取代。v4 只保留与架构无关的正确性设计，删除全部为跨服务一致性付出的机制。
> v4.1 修的 7 项见 §14.4。全部是「按 v4 的字面写代码会踩坑」的问题，一条架构决策都没动。

---

## 1. 决策记录：为什么从微服务改为单体

### 1.1 直接原因

v3 迭代 5 轮，**0 行业务代码**。而 5 轮中 60% 以上的问题是跨服务制造出来的：

| 争论过的问题 | 为什么存在 | 单体后 |
|---|---|---|
| `PAYING` 期间 settle 超时怎么收敛 | 订单库与库存库不在一个事务 | **不存在** |
| `order_pending_actions` 要不要加表 | 本地已提交、远端结果未知 | **不存在** |
| Outbox 三段式、lease、confirm 语义 | 事务提交后发消息可能失败 | 保留但大幅简化 |
| 跨服务调用顺序铁律 | 两个库的写入无原子性 | **不存在** |
| 投影漂移哨兵、补偿器 | Redis 不可信，需要重建 | 保留但只服务读路径 |
| `processed_messages` 跨阶段缺失 | 服务边界导致表归属混乱 | **不存在** |

**这些机制是“跨服务”的代价，不是“正确性”的必需。** 用本地事务消除它们，比用更多机制弥补它们更划算。

### 1.2 代价（诚实记录）

| 技术点 | 状态 |
|---|---|
| 跨服务最终一致性 | ❌ 消失（本地事务即强一致） |
| 分布式事务、Saga、补偿 | ❌ 消失 |
| Database per Service | ❌ 一个库 |
| 服务间调用契约、内部鉴权 | ❌ 消失 |
| 消息幂等消费 | ⚠️ 保留（MQ 事件仍可能重复） |
| Outbox | ⚠️ 保留（业务事件仍需可靠送达） |

**简历上不能再写“分布式”“最终一致性”**。改为写：高并发、防超卖、缓存优化、压测数据。

### 1.3 保留的核心设计（与架构无关，v3 已验证）

1. **数量变更与状态迁移同事务**（§4.2）
2. **Redis 只可否决、不可批准**（§4.4）—— 这是本项目最重要的一个设计判断
3. **守恒式更新**：`available-N / reserved+N`，不是只改一个字段
4. **逐条断言 `affected == 1`**：不是 `!= 0`
5. **MySQL 唯一权威 + 三条 SQL 不变式**
6. **状态机三段分离**（Order / Payment），含 `PAYING` 防支付与取消竞争
7. **幂等返回语义**：200 幂等成功 / 409 冲突，不是一个 400 打天下

### 1.4 一个被保留的反面论证

黑马点评的秒杀方案是「Redis + Lua `DECRBY` 扣减 → 异步落库」。**本方案明确不采用**，理由：

- 该方案在 `DECRBY` 成功、MySQL 落库失败时，Redis 库存永久少 1，**没有任何回补路径**
- 教程的隐含假设是「预热充足所以 MySQL 不会失败」，这是假设不是保证
- 相同问题也存在于它的 `SADD`（一人一单）：`SADD` 成功但下单失败 → 该用户被永久锁死

**本方案改为 Redis 只读预检**：它能否决（挡掉无效流量），但从不做批准。批准权 100% 在 MySQL 的 `WHERE available >= N`。

---

## 2. 架构与边界

### 2.1 拓扑

```
                    ┌──────────────┐
   Client ────────► │  FastAPI app │  ← 模块化单体（1 个进程，可多 worker）
                    └──────┬───────┘
                           │
          ┌────────────────┼────────────────┐
          ▼                ▼                ▼
     ┌────────┐      ┌─────────┐      ┌──────────┐
     │ MySQL  │      │  Redis  │      │ RabbitMQ │
     │ shop 库│      │ 闸门+缓存│      │ 业务事件  │
     └────────┘      └─────────┘      └────┬─────┘
                                            │
                                    ┌───────▼────────┐
                                    │ Celery worker  │
                                    │ + beat         │
                                    └────────────────┘
```

**关键**：RabbitMQ **不在下单关键路径上**。MQ 挂了，下单照样成功（事件积压在 outbox），恢复后补发。

### 2.2 模块划分（同一进程内的逻辑边界）

```
backend/
├── app/
│   ├── main.py                 # FastAPI 入口 + lifespan
│   ├── config.py               # pydantic-settings
│   ├── database.py             # async engine + session
│   ├── dependencies.py         # DI：session / redis / current_user
│   ├── core/
│   │   ├── exceptions.py       # 业务异常 + 统一 handler
│   │   ├── logging.py          # 结构化日志 + request_id
│   │   └── health.py           # live / ready / degraded
│   ├── models/                 # 按域拆文件（v3 的向量集中在一个 models.py）
│   │   ├── user.py
│   │   ├── product.py
│   │   ├── inventory.py
│   │   ├── order.py
│   │   └── infra.py            # outbox / processed_messages / idempotency_keys
│   ├── schemas/
│   ├── repositories/
│   ├── services/
│   │   ├── auth.py             # 从 user-service 搬
│   │   ├── user.py
│   │   ├── product.py
│   │   ├── inventory.py        # 库存唯一写入口
│   │   ├── projection.py       # stock:* 投影：rebuild / 缺失检测循环
│   │   └── order.py            # 订单状态机唯一写入口
│   ├── routers/
│   │   ├── auth.py / users.py  # 从 user-service 搬
│   │   ├── products.py
│   │   └── orders.py
│   ├── tasks/                  # Celery
│   │   ├── celery_app.py
│   │   ├── close_expired.py    # 超时关单
│   │   └── outbox_publisher.py
│   ├── consumers/
│   │   └── order_events.py     # MQ 消费（下游通知类）
│   └── scripts/
│       ├── gate.lua            # 只读闸门（零写命令）
│       ├── project.lua         # 投影写（EXISTS 守卫，不创建缺失 Key）
│       └── rebuild.py          # 手动重建入口（--sku / --all）
├── alembic/
├── tests/
├── pyproject.toml
├── Dockerfile
└── docker-compose.yml
```

**现有 `services/user-service` 的处理**：代码**原样搬迁**到 `backend/app/`，只改 import 路径。**验收标准是原 31 个测试全绿**——这是保护网，不是重写。

### 2.3 模块边界铁律（可静态验证）

```
只有 services/inventory.py 可以：
  - 读写 inventory 表的四个数量字段
  - 执行 gate.lua
  - 写 stock:* Key

只有 services/order.py 可以：
  - 更新 orders.state
```

```bash
# 写进 T09 验收
grep -rn "UPDATE inventory" backend/app/ | grep -v "services/inventory.py"   # 必须无输出
grep -rn "orders.state\|state = '" backend/app/services/ | grep -v order.py   # 必须无输出
```

### 2.4 健康检查：硬依赖 / 软依赖分级

| 依赖 | 是否决定 `ready` | 说明 |
|---|---|---|
| MySQL + 迁移完成 | ✅ 硬 | 缺了无法正确服务 |
| Redis | ❌ 软 | 闸门 fail-open，缓存降级直查 DB |
| RabbitMQ | ❌ 软 | outbox 积压但下单可用 |

`/health/ready` 只看 MySQL。**Redis 挂了绝不能返回 503**——否则负载均衡摘流量，fail-open 永远执行不到。

---

## 3. 数据模型（9 张表，1 个库）

```sql
-- ① 用户（现有，仅方言迁移）
users(
  id         CHAR(32) PRIMARY KEY,
  email      VARCHAR(255) NOT NULL UNIQUE,
  hashed_pw  VARCHAR(255) NOT NULL,
  full_name  VARCHAR(255),
  is_active  BOOL NOT NULL DEFAULT TRUE,
  created_at DATETIME(3) NOT NULL
)

-- ②③ 商品
products(
  id          CHAR(32) PRIMARY KEY,
  name        VARCHAR(255) NOT NULL,
  description TEXT,
  category    VARCHAR(64),
  status      ENUM('ON_SALE','OFF_SALE') NOT NULL DEFAULT 'ON_SALE',
  created_at  DATETIME(3) NOT NULL
)

skus(
  id         CHAR(32) PRIMARY KEY,
  product_id CHAR(32) NOT NULL,
  spec       VARCHAR(128),                    -- "颜色-尺寸"
  price      DECIMAL(10,2) NOT NULL,
  KEY idx_product (product_id)
)

-- ④ 库存（唯一权威）
inventory(
  sku_id    CHAR(32) PRIMARY KEY,
  total     INT NOT NULL,
  available INT NOT NULL,
  reserved  INT NOT NULL,
  sold      INT NOT NULL,
  version   BIGINT NOT NULL DEFAULT 0,
  CHECK (available >= 0 AND reserved >= 0 AND sold >= 0),
  CHECK (available + reserved + sold = total)         -- 不变式 ①，DB 强制
)

-- ⑤⑥ 订单（order_items 同时充当预占明细，不再单独建 reservation 表）
orders(
  order_no     VARCHAR(32) PRIMARY KEY,
  user_id      CHAR(32) NOT NULL,
  state        ENUM('CREATED','RESERVED','PAYING','PAID',
                    'FULFILLED','COMPLETED','CANCELLED','REJECTED') NOT NULL,
  amount_total DECIMAL(10,2) NOT NULL,
  expire_at    DATETIME(3) NOT NULL,                   -- 未支付超时点
  pay_deadline DATETIME(3) NULL,                       -- PAYING 死线
  paid_at      DATETIME(3) NULL,
  created_at   DATETIME(3) NOT NULL,
  updated_at   DATETIME(3) NOT NULL,
  KEY idx_user_created (user_id, created_at DESC),
  KEY idx_state_expire (state, expire_at),
  KEY idx_state_paydeadline (state, pay_deadline)
)

order_items(
  order_no VARCHAR(32) NOT NULL,
  sku_id   CHAR(32) NOT NULL,
  qty      INT NOT NULL,
  price    DECIMAL(10,2) NOT NULL,                     -- 下单时快照
  PRIMARY KEY (order_no, sku_id)
)

-- ⑦ 下单幂等（Redis 是快路径，本表是兜底）
idempotency_keys(
  user_id    CHAR(32) NOT NULL,
  idem_key   VARCHAR(64) NOT NULL,
  order_no   VARCHAR(32) NOT NULL,
  created_at DATETIME(3) NOT NULL,
  PRIMARY KEY (user_id, idem_key)
)

-- ⑧ 本地消息表（业务事件，非关键路径）
outbox(
  id            BIGINT AUTO_INCREMENT PRIMARY KEY,
  event_id      CHAR(32) NOT NULL UNIQUE,
  event_type    VARCHAR(64) NOT NULL,
  aggregate_id  VARCHAR(32) NOT NULL,
  payload       JSON NOT NULL,
  status        ENUM('PENDING','SENT','FAILED') NOT NULL DEFAULT 'PENDING',
  attempts      INT NOT NULL DEFAULT 0,
  next_retry_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  created_at    DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  sent_at       DATETIME(3) NULL,
  KEY idx_claim (status, next_retry_at)
)

-- ⑨ 消费幂等
processed_messages(
  message_id   CHAR(32) NOT NULL,
  consumer     VARCHAR(64) NOT NULL,
  processed_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
  PRIMARY KEY (message_id, consumer)
)
```

**为什么删掉 `stock_reservation` 表**：v3 建它是因为库存库与订单库分离，需要一个独立实体记录「占用」。单体下 `order_items` 就是占用明细——`SUM(qty) WHERE order.state='RESERVED'` 直接可查。多一张表就要多维护一套状态机同步，而它提供的信息量为零。

**为什么 `next_retry_at` 必须 `NOT NULL DEFAULT CURRENT_TIMESTAMP(3)`**：若允许 NULL，`next_retry_at <= NOW(3)` 求值为 UNKNOWN，claim 查询永远选不中任何新行 → 每条事件都不投递，且不报错（只看到 pending 缓慢增长）。这是 SQL 三值逻辑的经典坑。

---

## 4. 库存一致性（v3 精华，原样保留）

### 4.1 原则：数量变更与状态迁移同事务

> 任何改变 `inventory` 数量字段的操作，必须与 `orders.state` 的迁移在同一个事务内提交。

单体下这条**天然成立**（同库同事务），不需要额外机制保证。这是改单体最大的收益。

### 4.2 预占（下单 + 扣库存，一个事务）

```sql
BEGIN;
-- 1. 幂等兜底（Redis 未命中时）
INSERT INTO idempotency_keys(user_id, idem_key, order_no, created_at)
VALUES (:uid, :key, :ono, NOW(3));          -- 冲突 → 查出原 order_no 返回

-- 2. 订单头
INSERT INTO orders(order_no, user_id, state, amount_total, expire_at, created_at, updated_at)
VALUES (:ono, :uid, 'CREATED', :total, NOW(3) + INTERVAL 15 MINUTE, NOW(3), NOW(3));

-- 3. 明细（同时是预占明细）
INSERT INTO order_items VALUES (:ono, :sku, :qty, :price), ...;

-- 4. 按 sku_id 升序逐条扣减，每条断言 affected == 1
UPDATE inventory
   SET available = available - :qty,
       reserved  = reserved  + :qty,
       version   = version   + 1
 WHERE sku_id = :sku AND available >= :qty;
-- affected == 0 → 立即 ROLLBACK 整个事务 → 转 4.3 拒绝路径
-- affected  > 1 → 不可能（主键更新），ROLLBACK + 告警

-- 5. 状态迁移
UPDATE orders SET state='RESERVED', updated_at=NOW(3) WHERE order_no=:ono AND state='CREATED';
-- affected != 1 → ROLLBACK

-- 6. 业务事件（T13 加入，与业务同事务，不丢）
INSERT INTO outbox(event_id, event_type, aggregate_id, payload)
VALUES (:eid, 'order.reserved', :ono, :json);
COMMIT;
```

**幂等键冲突时的处理（关键，容易写错）**：

```python
try:
    async with session.begin():
        await do_reserve(...)        # 上面 6 步
except IntegrityError as e:
    if not is_duplicate_key(e, 'uk_user_key'):   # 只捕获幂等键冲突，其他照抛
        raise
    # 事务已回滚，用新事务查原订单
    async with session.begin():
        row = await session.get(IdempotencyKey, (uid, key))
    return 200, {"order_no": row.order_no, "idempotent": True}
```

**两个必须注意的点**：
1. **必须区分是哪个唯一键冲突**。`orders` 主键、`idempotency_keys` 主键都会抛 `IntegrityError`，只应对后者按幂等成功处理。用 `e.orig.args[0] == 1062` 再解析键名，不要笼统 catch。
2. **查原订单必须在回滚之后的新事务里**。在同一事务里 catch 再 SELECT，读到的是已回滚的快照，查不到。

**为什么先插 `CREATED` 再改 `RESERVED`，而不是直接插 `RESERVED`**：事务内这两次写对外不可见，但保留 `CREATED` 让状态机与 §5.1 的定义一致；更实际的原因是如果第 4 步失败回滚，§4.3 会插一条 `REJECTED`，两者共用同一套「先建后流转」的语义。直接插 `RESERVED` 会让 `CREATED` 变成永远不可达的死状态。

**四个必须遵守的细节**：

1. **判据是 `affected == 1`，不是 `affected != 0`**。`>1` 意味主键被破坏，是数据事故，必须单独告警而不是当成成功继续。
2. **UPDATE 语句数必须等于 `order_items` 行数**。少一条是「某 SKU 忘了扣」，多一条是「扣了不该扣的」。实现上 `for item in items_sorted: assert affected == 1`，单测断言 `len(items) == update_count`。
3. **按 `sku_id` 升序**是防死锁的关键：两个订单交叉持有 SKU 锁时，固定顺序可避免循环等待。
4. **任一条失败立即 `ROLLBACK`**，不是继续循环、不是部分提交。

**死锁处理**：捕获 MySQL `1213 / 1205` → 按原顺序重试 1 次 → 仍失败返回 503 让客户端重试。

### 4.3 拒绝路径（独立事务，不碰 inventory）

```sql
BEGIN;
INSERT INTO orders(state='REJECTED', ...);     -- 留痕，便于排查"为什么没抢到"
INSERT INTO order_items(...);
COMMIT;
```

**为什么拒绝也要落库**：用户投诉「我明明点到了」时，能查到是哪个 SKU 不足。不落库就只能靠日志猜。

**但要区分两种拒绝，落库策略不同**：

| 拒绝来源 | 是否落库 | 理由 |
|---|---|---|
| **闸门拒绝**（§4.4 返回 `0`） | ❌ **不落库**，只打点计数 | 削峰的意义就是「让它不到 DB」。若每个被拦请求都 `INSERT`，DB 压力原样回来，闸门白做 |
| **事务内库存不足**（`affected=0`） | ✅ 落 `REJECTED` 订单 | 已经进过事务、压过行锁，说明是真抢购，值得留痕 |

这个区分很重要：它让「削峰」与「可追溯」各归其位，而不是用一个策略同时满足两个相反的目标。

### 4.4 Redis 只读闸门（本项目最关键的设计判断）

```lua
-- gate.lua：零写命令
-- KEYS[1] = stock:{sku_id}
-- ARGV[1] = 需要的数量
local v = redis.call('GET', KEYS[1])
if not v then return -1 end                            -- Key 缺失 → fail-open
if tonumber(v) < tonumber(ARGV[1]) then return 0 end   -- 不足 → 终局拒绝
return 1                                               -- 看起来够 → 走 DB 裁决
```

| 返回值 | 动作 | 是否到达 DB |
|---|---|---|
| `-1` | Redis 无数据 / 超时 / 宕机 → fail-open | ✅ 到达 |
| `0` | **终局拒绝**，返回 409，**不查 DB** | ❌ **不到达（削峰发生在这里）** |
| `1` | **不被采信**，照常走 §4.2 的 MySQL 裁决 | ✅ 到达 |

**注意 `0` 的处理与 v3 不同。** v3 写的是「否决后必须由 MySQL 复核」——那样三种返回值**全部**会打到 DB，闸门只是多了一次 Redis 往返，**削峰效果为零**。这是 v3 的一个实质缺陷，v4 修正为「否决即终局」。

### 4.4.1 为什么「否决即终局」是安全的（完整论证）

这个设计成立依赖一条不变式：

> **`Redis.available ≥ MySQL.available`，恒成立。**

**为什么恒成立**：投影只在 `COMMIT` **之后**执行（§4.4.2），因此 Redis 反映的始终是「已提交的变更」，**不会比真实库存更少**。

重建是唯一可能破坏它的地方：`SET` 与并发的归还 `INCRBY` 竞争时，会把值写低（§4.4.4 有完整反例）。所以 rebuild 必须带 **version 写后校验**，校验发现并发写就重做，3 次仍不稳则 `DEL`。**这条不变式的成立依赖 rebuild 的这个实现细节**——v4 删掉 version 校验是一次实质退化，v4.1 已恢复。

**有了这条不变式，两个方向都安全**：

- **Redis 说不够**（`Redis < qty`）→ 因为 `MySQL ≤ Redis`，所以 `MySQL < qty` 也成立 → **真实一定不够** → 可以直接拒绝，不用查库。
- **Redis 说够** → 不采信（因为 `Redis` 可能偏高）→ 走 DB 守卫裁决 → 最多是「白跑一趟」，**不可能超卖**。

**结论：这个设计不会误拒，只会误放行；而误放行由 DB 的 `WHERE available >= N` 无条件拦截。** 这比 v3 的「可能误拒 → 需要复核」强一档。

### 4.4.2 投影同步（写路径的唯一约束）

投影写**必须走 Lua 原子脚本**，不能用裸 `DECRBY`：

```lua
-- project.lua：Key 不存在时绝不创建
-- KEYS[1] = stock:{sku_id}
-- ARGV[1] = delta（负数为扣减，正数为归还）
if redis.call('EXISTS', KEYS[1]) == 0 then
  return -1                    -- Key 不存在 → 不创建，保持 fail-open
end
return redis.call('INCRBY', KEYS[1], ARGV[1])
```

```
事务 COMMIT 成功
  └─► 逐 SKU 执行 project.lua
        ├─ 返回数值 → 结束
        ├─ 返回 -1  → Key 本就不存在 → 无事可做（已处于 fail-open）
        └─ 抛异常 / 超时 → DEL stock:{sku}      ★ 所有写失败都 DEL

释放事务 COMMIT 之后：delta = +qty
结算事务 COMMIT 之后：无操作（available 不变，只有 reserved → sold）
```

**为什么不能直接 `DECRBY`（v4 的真实缺陷，v4.1 修正）**：
Redis 的 `DECRBY` 对**不存在的 Key 会当作 0 然后相减**，结果是负数。完整故障链：

1. 某次投影失败 → `DEL stock:{sku}`
2. 下一笔成功事务在 `COMMIT` 后执行 `DECRBY stock:{sku} 5` → Key 不存在 → 被创建为 `-5`
3. 闸门读到 `-5`，`-5 < 5` → 返回 `0` → **该 SKU 的所有请求被终局拒绝，直到有人手动重建**

一个「清理动作」反而制造了「永久误拒」。加 `EXISTS` 守卫后，缺失的 Key 保持缺失（fail-open），不会被写坏。

**为什么所有写失败都要 `DEL`，不只是扣减（v4 只写了 DECRBY 方向）**：

| 方向 | 失败后保留旧值的后果 | 处置 |
|---|---|---|
| `DECRBY`（扣减） | 旧值偏高 → 安全，但基线已错 | `DEL`（避免下次基于错误基线继续扣） |
| `INCRBY`（归还） | **旧值偏低 → 直接误拒** | `DEL`（必须） |

扣减失败偏向「无害」，归还失败偏向「有害」，**两者都不能留**。v4 原文只处理了前者，是不对称的。

**为什么投影写必须在 `COMMIT` 之后**：
- 放在 commit 前 → 事务回滚时 Redis 已扣 → **Redis 偏低 → 会误拒**
- 放在 commit 后 → 最坏情况是进程崩溃导致 Redis 没扣 → **Redis 偏高 → 只误放行，DB 拦截** → 安全

**一句话：投影永远「宁可高估」库存，绝不「低估」。** 高估的代价是多打几次 DB，低估的代价是有货卖不出去。

### 4.4.3 为什么闸门绝不做扣减

一旦写 `DECRBY`，Redis 就参与了状态变更。此时若 MySQL 失败，Redis 库存永久错账且**没有回补路径**——这正是黑马点评方案的隐患（`DECRBY` 成功、MySQL 落库失败时库存永久少 1）。

只读闸门让 Redis 变成**纯粹的可丢弃缓存**：任何时刻 `FLUSHALL` 都不影响正确性，只是削峰暂时失效直到重建完成。

### 4.4.4 投影重建（带 version 写后校验）

**v4 的 rebuild 是错的，v4.1 修正。** v4 写「读 `available` → `SET` → 完事」，并论证「与 `DECRBY` 竞争最多偏高，安全」。它只看了**扣减**方向，漏了**归还**方向：

```
rebuild 读到 DB available = 90
释放事务提交：DB available = 100，随后 INCRBY Redis（90 → 100）
rebuild SET 90                                    ← 覆盖掉刚才的 INCRBY
结果：Redis = 90 < DB = 100                        ← 偏低
```

偏低会让闸门返回 `0`（终局拒绝），**直接推翻 §4.4.1 的核心结论**。而且这不是理论风险：`close_expired` 每 10s 跑一次（§8），取消/超时释放与 rebuild 撞上的概率不低。

**正确实现：写入后校验 `version`。**

```python
async def rebuild(sku_id) -> bool:
    for _ in range(3):
        available, version = (await db.execute(
            select(Inventory.available, Inventory.version)
            .where(Inventory.sku_id == sku_id)
        )).one()
        await redis.set(f"stock:{sku_id}", available)
        # 写后重读：期间是否有事务提交过？（version 在 §4.2/§4.5 的 UPDATE 中递增）
        now_version = await db.scalar(
            select(Inventory.version).where(Inventory.sku_id == sku_id)
        )
        if now_version == version:
            return True                      # 无并发写 → SET 的值仍然有效
        # 有并发写 → SET 可能覆盖了它的投影 → 重做
    await redis.delete(f"stock:{sku_id}")    # 3 次仍不稳 → DEL，退回 fail-open
    return False
```

**为什么 3 次失败要降级为 `DEL`，而不是「就用最后一次的值」**：最后一次 `SET` 之后仍有事务提交过，那个值可能偏低。留着它 = 留一个会误拒的 Key；`DEL` 则明确退化为 fail-open（只损失削峰，不损失正确性）。**在「可能误拒」与「暂时不削峰」之间，永远选后者。**

代价：一次 rebuild 最多 3 次 DB 往返。但它是低频操作（启动 / 缺失检测），不在下单路径上。

**触发时机**（三条，全部要落地）：

| 时机 | 实现 | 交付任务 |
|---|---|---|
| 进程启动 | lifespan 内遍历 `inventory` 全量重建 | T08 |
| Key 缺失自动补 | 后台协程每 60s 扫一遍（见 §4.4.5） | T08 |
| 手动 | `python -m app.scripts.rebuild --sku <id>` / `--all` | T08 |

v4 原文写「`DEL` 后由对账任务补回」，但 v4 的任务清单（§8）里**根本没有对账任务**——这是个悬空引用，导致 `DEL` 之后该 SKU 永久 fail-open、削峰永久失效。v4.1 补上缺失检测循环，见下节。

### 4.4.5 投影缺失检测（v4.1 新增，替换悬空的「对账任务」）

§4.4.2 的 `DEL` 是安全兜底，但**没有任何东西把 Key 建回来**，该 SKU 就永久 fail-open。v4 在这里引用了一个不存在的任务，是真实的断链。

```python
# app/services/projection.py
async def rebuild_missing_loop(interval: float = 60.0):
    """每 60s：inventory 里有、Redis 里没有的 SKU，补建投影。"""
    while True:
        await asyncio.sleep(interval)
        skus = (await db.scalars(select(Inventory.sku_id))).all()
        for batch in chunked(skus, 1000):                     # 批量，避免 10 万次往返
            keys = [f"stock:{s}" for s in batch]
            flags = await redis.exists(*keys)                 # pipeline 语义
            for sku, n in zip(batch, flags):
                if n == 0:
                    await rebuild(sku)                        # 走 §4.4.4 的 version 校验版本
```

**为什么用「定期全量 `EXISTS` 扫描」而不是「`DEL` 时写待重建集合」**：

- `DEL` 的触发原因很可能就是 Redis 异常——此时写集合同样会失败，标记直接丢了
- 全量扫描不依赖 `DEL` 那一刻 Redis 还活着，是**唯一不会漏**的方式
- 成本可控：10 万 SKU / 批 1000 = 100 次往返，Redis 侧毫秒级；60s 一次，对 DB 只读主键

**为什么不比对 `available` 数值**：那要把 10 万个 DB 值与 Redis 值逐个比对，是 O(n) 双向读，成本高一个数量级。而**「Key 不存在」是唯一需要主动修的状态**——偏低已由 §4.4.4 的 version 校验挡住，偏高无害。检测「不存在」用 `EXISTS` 就够。

**多副本重复执行是否有害**：两个 worker 同时 rebuild 同一 SKU，都读 `(90, v5)`、都 `SET 90`、都重读到 `v5` → 都成功。结果正确，无需分布式锁。

**「存在但为负数」的 Key 怎么办**：`EXISTS` 查不出值是否为负。但这只可能由 v4 的裸 `DECRBY` 缺陷产生（v4.1 已消除该路径）。若测试环境被旧版本污染过，启动时的全量重建用 `SET` 覆盖，天然会把它改写为合法值——**不需要额外检测负数**。

### 4.4.6 这个设计的边界：削「持续流量」，不削「瞬时并发」

**必须诚实写下这条限制**：只读闸门在库存耗尽的那一刻，所有并发请求读到的是**同一个值**（例如 100），因此**全部放行到 DB**。穿透量约等于那一瞬间的并发数。

此后投影被 `DECRBY` 更新，后续请求才会被挡住。所以：

| 流量形态 | 闸门效果 |
|---|---|
| **持续流量**（请求陆续到达，如 30s 秒杀） | ✅ 有效，拦截率 90%+ |
| **瞬时并发**（1000 个请求同一毫秒到达） | ❌ 穿透，DB 压力等于没有闸门 |

**这是只读闸门的固有代价**。要消除它，只能让闸门「预扣」（Redis 参与状态变更），而那会引入黑马点评式的错账风险——**本项目的选择是接受穿透，而不是接受错账**。

穿透本身是安全的（DB 守卫仍会拦截，**不会超卖**），只是那一刻 DB 要扛住这批请求。实测中单 SKU 的 `UPDATE ... WHERE available >= N` 在 100-500 并发下表现良好，因为只有真正抢到的那 100 个会成功，其余立即因 `affected=0` 回滚。

**要抗瞬时洪峰，正确手段是上游限流**（nginx `limit_req`，列入 P4 交付），而不是让 Redis 记账。

### 4.5 释放与结算

```sql
-- 释放（取消/超时）：reserved → available
UPDATE inventory SET available = available + :qty,
                     reserved  = reserved  - :qty,
                     version   = version   + 1
 WHERE sku_id = :sku AND reserved >= :qty;
-- affected != 1 → ROLLBACK

-- 结算（支付成功）：reserved → sold
UPDATE inventory SET reserved = reserved - :qty,
                     sold     = sold     + :qty,
                     version  = version  + 1
 WHERE sku_id = :sku AND reserved >= :qty;

-- 两者都必须与 orders.state 迁移同事务
```

#### 结算必须与 `PAYING → PAID` 同一个事务（v4 表述含糊，v4.1 定死）

```
BEGIN;
  UPDATE orders SET state='PAID', paid_at=NOW(3)
   WHERE order_no=:ono AND state='PAYING';       -- affected=0 → ROLLBACK + 幂等退出
  UPDATE inventory SET reserved=reserved-:qty,
                       sold    =sold    +:qty,
                       version =version +1
   WHERE sku_id=:sku AND reserved >= :qty;       -- affected != 1 → ROLLBACK
  INSERT INTO outbox(...);                       -- T13 加入，同事务
COMMIT;
```

**失败即整体回滚，订单仍是 `PAYING`**，不存在「PAID 但库存没结算」。三个理由：

1. §4.6 ③ 要求 `sold == SUM(qty WHERE state IN ('PAID','FULFILLED','COMPLETED'))`。分两个事务提交，中间必然有一段 `PAID` 而 `sold` 未加——**每一次支付都会短暂违反不变式**。对账脚本会被训练成「忽略这个差异」，然后真正的事故也一起被忽略。
2. 分事务后若结算失败，**没有任何任务会补偿**：`close_expired` 只扫 `RESERVED`，`pay_timeout` 只扫 `PAYING`，`PAID + reserved 未清零` 是永久卡死。
3. 单体下这就是同一个 MySQL 事务，**没有理由不这么做**——正是 §1.1 里「`PAYING` 期间 settle 超时怎么收敛 → 不存在」的具体兑现。

**回滚后谁推进**：`pay_timeout`（§8）扫到 `PAYING AND pay_deadline < NOW()` 时先查网关——网关成功则**重试结算事务**（不是退回 `RESERVED`），失败/无终态才退回。外部网关的重复回调由 `WHERE state='PAYING'` 的条件更新天然幂等。

**幂等锚点**：`UPDATE orders SET state='CANCELLED' WHERE order_no=? AND state='RESERVED'` 的 affected rows。`affected=0` 说明状态已迁移过，**直接返回 200 幂等成功，绝不重复改库存**。

这比「查状态再判断」可靠：查和改之间有窗口，而条件更新的判断与执行是原子的。

### 4.6 四条不变式（测试与验收的唯一判据）

```sql
-- ① 守恒（DB CHECK 强制，逐 SKU）
available + reserved + sold = total

-- ② 预占与订单一致
--    ★ 必须包含 PAYING：支付进行中库存仍占着（§5.2），漏掉会误报
reserved == (SELECT COALESCE(SUM(oi.qty),0) FROM order_items oi
             JOIN orders o ON o.order_no = oi.order_no
             WHERE o.state IN ('RESERVED','PAYING'))

-- ③ 售出与已支付订单一致
sold == (SELECT COALESCE(SUM(oi.qty),0) FROM order_items oi
         JOIN orders o ON o.order_no = oi.order_no
         WHERE o.state IN ('PAID','FULFILLED','COMPLETED'))

-- ④ 投影不得低估（软约束，恒不等式）
--    Redis - MySQL > 0  → 正常滞后（已提交的扣减尚未投影），不告警
--    Redis - MySQL = 0  → 完全同步
--    Redis - MySQL < 0  → 违反！可能是「COMMIT 前 DECRBY」或「rebuild 被 INCRBY 覆盖」
--                         （§4.4.4 的 version 校验就是防后者），必须告警
Redis stock:{sku} >= inventory.available
```

**④ 为什么是 `>=` 而不是 `==`**：投影更新发生在 `COMMIT` 之后，所以 Redis 天然滞后于 DB。要求两者相等会让对账脚本只在高并发下报错——而那时恰恰是最不该被打扰的时候。**要求的是「不低估」，这是个恒等式，违反即代码 bug。**

**② 的 `IN ('RESERVED','PAYING')` 是这一版最容易写错的地方**：直觉上「预占 = RESERVED」，但 `PAYING` 是「资源仍被占用、只是状态在流转」。把它漏掉，任何一笔支付中的订单都会让对账误报差异——而支付窗口有 90 秒，压测时几乎必然命中。**对账脚本误报一次，就会被关掉，然后永远不会再被信任。**

①②③ 是硬约束（失败即数据事故，必须告警）；④ 是软约束（失败只影响削峰，自动重建）。

**这四条就是 T09 和 T16 的全部验收逻辑。** 任何库存相关的测试，最终都归结为「跑完之后这四条是否成立」。

---

## 5. 订单状态机

### 5.1 Order 8 态

| 状态 | 含义 | 允许迁移到 |
|---|---|---|
| `CREATED` | 已落单，库存未定 | `RESERVED` / `REJECTED` |
| `RESERVED` | 库存已占，待支付 | `PAYING` / `CANCELLED` |
| **`PAYING`** | **支付进行中（互斥区）** | `PAID` / `RESERVED` |
| `PAID` | 已支付 | `FULFILLED` |
| `FULFILLED` | 已发货 | `COMPLETED` |
| `COMPLETED` | 终态 | — |
| `CANCELLED` | 终态（取消/超时） | — |
| `REJECTED` | 终态（库存不足） | — |

**`PAYING` 没有到 `CANCELLED` 的边。** 这是本项目最容易被忽略、也最容易出事故的约束：支付进行中允许取消，会出现「钱已扣、单已关」的荒谬状态。

### 5.2 支付与取消的竞争

```
用户点支付 → RESERVED → PAYING（写 pay_deadline = now + 90s）
   期间：cancel 返回 409 PAYMENT_IN_PROGRESS
   期间：超时关单任务不扫（扫描条件不含 PAYING）

支付回调成功 → ★ 同一个事务：
     PAYING → PAID（写 paid_at）
     inventory: reserved → sold
     outbox: order.paid
   任一失败 → 整体回滚，订单仍 PAYING，等回调重试

支付回调明确失败 → PAYING → RESERVED（可重新支付）

pay_deadline 到期仍未终态 → pay_timeout（§8）查网关：
   ├─ 网关成功（回调曾失败）→ 重试结算事务，成功则 PAID
   └─ 网关失败/无终态        → PAYING → RESERVED
```

**两个硬约束**：`pay_deadline(90s) < expire_at 兜底宽限`。否则用户在支付中，库存已被超时任务释放。

**v4 写的「支付成功即 PAID，之后无论结算成败都不回退」是错的，v4.1 删除。** 它把 `PAID` 与结算拆成两个事务，后果是三重的：§4.6 ③ 每次支付都被短暂违反；结算失败时订单停在 `PAID` 且库存停在 `reserved`，**没有任何任务扫得到它**（`close_expired` 只看 `RESERVED`，`pay_timeout` 只看 `PAYING`）；库存永远占着，订单永远发不了货。详见 §4.5。

### 5.3 状态迁移的唯一入口

```python
# app/services/order.py
VALID_TRANSITIONS = {
    'CREATED':   {'RESERVED', 'REJECTED'},
    'RESERVED':  {'PAYING', 'CANCELLED'},
    'PAYING':    {'PAID', 'RESERVED'},      # 注意：无 CANCELLED
    'PAID':      {'FULFILLED'},
    'FULFILLED': {'COMPLETED'},
}

async def transition(session, order_no, from_state, to_state) -> bool:
    """条件更新实现状态迁移。返回 False 表示状态不符（已被其他流程处理）。"""
    # 用 raise 而非 assert：assert 在 python -O 下会被移除，等于校验消失
    if to_state not in VALID_TRANSITIONS.get(from_state, set()):
        raise InvalidTransition(f"{from_state} -> {to_state}")
    result = await session.execute(
        update(Order)
        .where(Order.order_no == order_no, Order.state == from_state)
        .values(state=to_state, updated_at=func.now(3))
    )
    return result.rowcount == 1
```

**为什么用条件更新而不是先查后改**：查与改之间有窗口，并发下两个流程可能都读到 `RESERVED` 然后各自迁移。条件更新把判断和执行合并为一次原子操作，`rowcount == 0` 就是不成立的证据。

**单测要求**：枚举全部 `(from, to)` 组合，断言合法边通过、非法边抛异常。特别断言 `PAYING → CANCELLED` 被拒绝。

---

## 6. 缓存设计（v4 新增，黑马点评里该抄的部分）

### 6.1 商品详情缓存

```
GET /api/v1/products/{id}
  → 查 Redis cache:product:{id}
  → 命中 → 返回（含逻辑过期时间）
  → 未命中 → 查 DB → 回填 Redis
```

### 6.2 缓存三兄弟

| 问题 | 现象 | 方案 |
|---|---|---|
| **穿透** | 查不存在的 ID，每次打 DB | 空值缓存（`""` + 短 TTL 60s）+ 参数校验 |
| **击穿** | 热点 Key 过期瞬间大量请求打 DB | **互斥锁**（`SET NX EX 10`）重建，失败方短暂自旋后返回旧值 |
| **雪崩** | 大量 Key 同时过期 | TTL 加随机抖动（`base + rand(0, 300s)`） |

**击穿为什么用互斥锁而不是逻辑过期**：逻辑过期会让所有读者都拿到陈旧数据，而本项目商品价格变动需要较快生效。互斥锁只让一个请求去重建，其余等 10-50ms——对商品详情页可接受。**逻辑过期适合「宁可给旧数据也不能等」的场景**（如首页推荐），不适用于价格。

### 6.3 缓存与库存的边界

**库存不走商品缓存**。库存有独立的 `stock:{sku}` Key 和闸门脚本（§4.4），语义完全不同：

- `cache:product:*` 是「数据副本」，追求命中率，可以陈旧
- `stock:*` 是「预检信号」，追求削峰，允许丢失

混在一起会出现「商品缓存刷新时把库存覆盖成旧值」的问题。

---

## 7. 异步与可靠消息（简化版 Outbox）

### 7.1 MQ 的真实角色：业务事件，不是关键路径

**明确不采用「MQ 异步下单」。** 理由：

| 维度 | 异步下单 | 同步下单（本方案） |
|---|---|---|
| 用户感知 | 需轮询等结果 | 立即知道成功/失败 |
| 一致性 | 订单与库存最终一致 | 强一致 |
| 故障面 | MQ 挂了就不能下单 | MQ 挂了照常下单 |
| 削峰手段 | 靠队列缓冲（内存/磁盘堆积） | 靠 Redis 闸门（不进 DB） |

**削峰的本质是「让无效请求不到达 DB」，不是「把请求堆进队列」。** Redis 闸门在入口就挡掉 99% 的无效请求，效果比异步队列更好，且没有「队列积压导致延迟雪崩」的风险。

MQ 用于**下游事件**：订单支付成功 → 发货通知、积分、统计。这些「丢一次不致命、但希望可达」的场景，才需要 MQ + outbox。

### 7.2 Outbox 发布（单进程版，比 v3 简单一级）

```
事务内：INSERT INTO outbox(...) VALUES (..., 'PENDING');   -- 与业务同事务
事务外（后台协程，每 500ms）：
  BEGIN;
    SELECT * FROM outbox
     WHERE status='PENDING' AND next_retry_at <= NOW(3)
     ORDER BY id LIMIT 50
     FOR UPDATE SKIP LOCKED;
    -- publish + confirm 必须在事务外，见下
  COMMIT;                       -- 先释放行锁
  for row in rows:
      await channel.basic_publish(...)   # 事务外
      await confirm                       # 事务外
      UPDATE outbox SET status='SENT', sent_at=NOW(3) WHERE id=row.id;
```

**为什么 publish 必须在事务外**：`confirm` 的等待时间不可控（网络抖动时可达数秒）。放在事务内会让连接持有时间取决于 MQ 延迟，高并发下直接打满连接池。

**失败处理**：`attempts += 1`，退避 `LEAST(1 << attempts, 60)` 秒，**永不放弃**（`FAILED` 只是「退避更久 + 告警」，仍会被 claim）。

**承诺的准确表述**：只要 broker 最终可达，事件必被投递。**不承诺恰好一次**——重复投递由消费端幂等吸收。

### 7.3 消费幂等

```python
async def handle(msg):
    async with session.begin():
        result = await session.execute(
            insert(ProcessedMessage).prefix_with('IGNORE')
            .values(message_id=msg.id, consumer='order-events')
        )
        if result.rowcount == 0:
            return              # 重复消息，直接返回（事务内无其他写入）
        await do_business(msg)
```

**`INSERT IGNORE` 必须是事务的第一条语句**，且在业务写入之前。若放在后面，业务已经写了一半才发现重复，回滚成本更高。

**清理**：beat 每日删除 `processed_at < NOW() - INTERVAL 30 DAY`。

### 7.4 消息重试（简化版）

| 层 | 手段 | 次数 |
|---|---|---|
| 业务失败 | TTL 队列 + DLX 回原队列（10s / 60s / 300s） | 3 次后进 DLQ |
| 消费异常 | `nack(requeue=False)` → DLX → DLQ | 立即 |

**不用 `requeue=True` 做重试**：原消息原样回队，header 不变，重试计数无法递增 → 无限打转打满 CPU。这是线上最常见的事故。

**DLQ 有落库消费者**：消费后写 `dead_letters` 表并 ack，人工从表重放。不是「无消费者干等」。

---

## 8. 超时关单与后台任务

| 任务 | 周期 | 条件 | 动作 |
|---|---|---|---|
| `close_expired` | 10s | `state='RESERVED' AND expire_at < NOW()` | 同事务：`state='CANCELLED'` + 库存 `reserved→available` |
| `pay_timeout` | 10s | `state='PAYING' AND pay_deadline < NOW()` | 查网关：**成功 → 重试结算事务**（§4.5）；失败/无终态 → `state='RESERVED'`，不碰库存 |
| `outbox_publisher` | 500ms | `status='PENDING' AND next_retry_at <= NOW()` | 见 §7.2 |
| `rebuild_missing` | 60s | `EXISTS stock:{sku}` = 0 的 SKU | 走 §4.4.4 重建（app 内后台协程） |
| `cleanup_processed` | 24h | `processed_at < NOW() - 30d` | 删除 |

**`close_expired` 必须用 `SELECT ... FOR UPDATE SKIP LOCKED` 批量取**，避免多副本重复处理。每个订单的处理是独立事务，不批量提交——一批里一条失败不能影响其他条。

**`pay_timeout` 承担两件事**：① 网关无终态 → 退回 `RESERVED`；② **网关已成功、但结算事务曾失败回滚 → 重试结算**。第二种是 v4.1 新增的：结算与 `PAID` 同事务（§4.5）后，失败的订单会停在 `PAYING`，必须有任务把它推过去，否则永远卡住——这正是 v4 删掉 `settle_paid_orders` 后留下的洞。

**`rebuild_missing` 为什么在 app 进程内而不是 Celery**：每 60s 一次、单次毫秒级、无状态。P2 阶段（T08）还没有 `celery-worker` 容器（§10），做成 Celery 任务会多一个容器依赖。与 §7.2 的 `outbox_publisher` 同类，用 lifespan 里的后台协程。多副本重复执行无害（§4.4.5）。

---

## 9. 压测与验收

### 9.1 三个场景

| 场景 | 配置 | 判据 |
|---|---|---|
| **A 秒杀** | 1000 用户 / 100 库存 / 30s，`spawn_rate=50`（**持续加压，非瞬时洪峰**） | **超卖 = 0**（唯一硬指标）；四条不变式全成立；**记录**总请求数、DB 实收请求数、闸门拦截率三个数字 |
| **B 混合** | 读:写 = 9:1，500 并发 / 5min | P99 < 200ms；5xx < 0.1% |
| **C 缓存** | 1000 不同商品 ID 循环读 | 命中率 > 90%；DB QPS 显著低于请求 QPS |

**为什么拦截率不设固定门槛**：它完全取决于流量形态。`spawn_rate=50` 下请求陆续到达，拦截率可达 90%；如果把 1000 个用户一次性起满，第一批并发全部穿透，拦截率会很难看——**但那不是设计缺陷，是 §4.4.6 已经写明的固有边界**。

所以判据只承诺「**不超卖**」，其余三个数字作为**观测量如实记录**。用一个会被流量形态左右的数字当门槛，等于给自己埋一个假失败的验收。

### 9.2 统计口径（关键）

**业务成败不看 HTTP 码，看数据库终态。**

秒杀场景下大量 409（库存不足）是**预期行为**，不能算错误。判据：

```sql
-- 压测停止后静置 30s，然后：
SELECT state, COUNT(*) FROM orders GROUP BY state;
-- 预期：
--   RESERVED             ≈ 100                           抢到的
--   REJECTED             = 到达 DB 且库存不足的数量（远小于 900，取决于穿透量）
--   RESERVED + REJECTED <= 总请求数                        差额 = 闸门拦截数
--   无 CREATED 残留

-- 四条不变式（§4.6）全部为 0 差异
```

**为什么 `REJECTED` 不是 900（v4 写错了，v4.1 修正）**：§4.3 明确规定「闸门拒绝（返回 `0`）不落库，只打点计数」。1000 用户抢 100 库存，绝大部分请求在闸门就被拒了，**根本不会产生订单记录**。按 v4 的 `REJECTED = 900` 去断言，测试必然误红——而且会把人引向「是不是闸门没生效」的错误排查方向。

**能断言的只有这一条**：`RESERVED + REJECTED ≤ 总请求数`。差额就是闸门拦截数，用独立指标记录：

```
gate_rejected_total / gate_total                      → 闸门拦截率（观测量，不设门槛）
db_arrived_total = RESERVED + REJECTED + 5xx 失败数   → DB 实际承受的请求量
```

这也解释了 §9.1 为什么不给拦截率设门槛：它就是「总请求 − (RESERVED + REJECTED)」占的比例，完全由流量形态决定（§4.4.6），不是系统质量的度量。

**「超卖 = 0」的准确定义**：`sold + reserved ≤ total` 对所有 SKU 成立，且没有出现「订单数 > 库存数」的情况。

### 9.3 压测必须报告的指标

不能只报 QPS 和 P99，还要报：

1. **超卖数**（必须 0，这是唯一不可妥协的指标）
2. **闸门拦截率**（Redis 挡掉了多少请求）
3. **DB 实际 TPS**（证明削峰有效）
4. **缓存命中率**
5. **连接池等待时间**（判断是否需要调大 pool_size）

只报 QPS 不讲超卖，在懂行的人看来等于没测。

---

## 10. 部署拓扑

| 阶段 | 容器数 | 内容 |
|---|---|---|
| P0 | **4** | mysql, redis, rabbitmq, app |
| P3 | **6** | + celery-worker, celery-beat |
| P4 | **9** | + nginx, prometheus, grafana |

**为什么 P0 就把 RabbitMQ 起齐**：它是基础设施，不是随业务长的。放到 P3 再加，等于让 T13 既要写 outbox 又要改 compose，两个验收混在一起。**基础设施一次到位，后续只加应用容器。**

**对比 v3**：P0 是 4 个容器但内容是「4 个 PG 实例 + user-service」共 5 个，v4 是 4 个（1 个 MySQL 承载全部表）。**这是改单体最直观的收益。**

**MySQL 启动必须自动迁移**：Dockerfile 的 `CMD` 前置 `alembic upgrade head`。否则 `docker compose up` 后表不存在，所有接口 500——这是原项目的 OPS-01 缺陷。

```dockerfile
CMD alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000
```

**验收**：`docker compose down -v && docker compose up -d --wait` 后，**不做任何手工操作**，`curl /health/ready` 返回 200。

---

## 11. 任务清单（16 项 / 5 阶段）

### P0 基座｜T01–T03

#### T01 MySQL 化 + Compose 重排
- **依赖**：无
- **文件**：`docker-compose.yml`[改]、`infrastructure/mysql/init.sql`[新]、`.env.example`[改]、`Makefile`[改]
- **原理**：PostgreSQL → MySQL 8.0；删 4 个多余的 PG 实例（users/products/orders/payments/delivery）合并为 1 个；Redis / RabbitMQ 保留；RabbitMQ 管理端口绑 `127.0.0.1`（避免公网暴露）。
- **验收**：`docker compose config --services | wc -l` = **4**；无 `postgres` 字样；MySQL 可连；**`down -v && up -d --wait` 后全部 healthy**。

#### T02 user 模块并入单体
- **依赖**：T01
- **文件**：`services/user-service/app/**` → `backend/app/**`[搬迁]、`pyproject.toml`[改]、`alembic/`[改]、`tests/`[搬迁]
- **原理**：代码原样搬运，只改 import 路径与配置来源。`postgresql.UUID` → `sa.Uuid(as_uuid=True)`（MySQL 渲染 `CHAR(32)`，Python 侧仍是 `uuid.UUID`）。
- **验收**：**原 31 个测试全绿**；`alembic upgrade head` 后 `SHOW CREATE TABLE users` 含 `id char(32)`；`/api/v1/auth/login` 可用。
- **说明**：这是**搬迁不是重写**。31 个测试就是保护网，任何一个变红都说明搬运出错。

#### T03 公共基座
- **依赖**：T02
- **文件**：`app/core/{exceptions,logging,health}.py`[新]、`app/main.py`[改]、`app/dependencies.py`[改]
- **原理**：统一异常处理（业务异常 → 4xx，未知异常 → 500 且不泄露堆栈）；结构化日志带 `request_id`；三级健康检查（live/ready/degraded，§2.4）。
- **验收**：① 故意抛异常 → 500 响应体不含堆栈，日志有 `request_id` ② 停 Redis → `ready`=200 且 `degraded` 列出 redis ③ 停 MySQL → `ready`=503。

**P0 出口门**：`down -v` 冷启动自动可用；31 测试全绿；健康检查分级正确。

---

### P1 商品与缓存｜T04–T06

#### T04 商品 / SKU 模块
- **依赖**：T03
- **文件**：`app/models/product.py`[新]、`app/schemas/product.py`[新]、`app/repositories/product.py`[新]、`app/services/product.py`[新]、`app/routers/products.py`[新]、`alembic/versions/0002_*.py`[新]
- **原理**：SPU（products）+ SKU（skus）两层；SKU 是库存与下单的最小单位。
- **验收**：① 创建商品 → 建 SKU → 可查询 ② 下架商品后下单返回 404 ③ 分页正确 ④ 迁移可回滚（`downgrade` 后表消失）

#### T05 缓存三兄弟
- **依赖**：T04
- **文件**：`app/services/cache.py`[新]、`app/routers/products.py`[改]
- **原理**：§6.2。穿透用空值缓存、击穿用互斥锁、雪崩用 TTL 抖动。
- **验收**：① 查不存在 ID 1000 次 → DB 只被查 1 次 ② 删缓存后 100 并发 → **只有 1 个请求打到 DB**（互斥锁生效）③ TTL 带随机抖动（连续建 100 个 Key，过期时间不同）④ 停 Redis → 商品详情仍可用（降级直查 DB）

#### T06 索引与慢查询（商品域）
- **依赖**：T04
- **文件**：`alembic/versions/0003_*.py`[新]、`docs/perf.md`[新]
- **原理**：按查询模式给 `products` / `skus` 建索引；开启慢查询日志（`long_query_time=0.1`）。
- **验收**：① `EXPLAIN` 商品列表 / SKU 查询走索引（`type != ALL`）② **10 万 `products` / `skus` 下：按 `(category, status)` 分页、按 `product_id` 查 SKU，均 < 10ms** ③ 慢查询日志中无 `products` / `skus` 全表扫描
- **说明**：v4 原写「10 万订单下按用户查订单」，但 `orders` 表到 T07 才建，**本任务执行时表不存在，验收根本跑不了**。订单域索引的验证后移到 T10 验收⑥，那里才第一次有 `orders` 表可灌数据。

**P1 出口门**：商品可增删改查；缓存三兄弟各有可验证的证据；慢查询清零。

---

### P2 库存与预占｜T07–T09

#### T07 交易数据模型 + 预占事务（service 层，无 HTTP）
- **依赖**：T03
- **文件**：`app/models/inventory.py`[新]、`app/models/order.py`[新]、`app/models/infra.py`[新]（先只含 `idempotency_keys`）、`app/services/inventory.py`[新]、`app/services/order.py`[新]（`transition` + `reserve`）、`alembic/versions/0004_*.py`[新]
- **原理**：**一次迁移建四张表**——`inventory`、`orders`、`order_items`、`idempotency_keys`（§3），订单域索引（`idx_user_created` 等）随表创建。`reserve()` 实现 §4.2 的六步事务（第 6 步 outbox 留到 T13）；`transition()` 实现 §5.3 的条件更新状态机。
- **为什么订单表必须在这里建**：预占 = 「写 `orders` + 写 `order_items` + 扣 `inventory`」，三者同事务（§4.1）。**没有订单表就没有预占**；不变式 ②③ 也都要 join `orders`（§4.6）。v4 把订单表放到 T10，直接导致 T07 验收③、T09 验收① 无法执行——这是 v4 的阶段编排循环，v4.1 修正。
- **验收**：
  ① `SHOW CREATE TABLE inventory` 含两个 CHECK
  ② **`UPDATE inventory SET reserved=reserved+1` 被 DB 拒绝**（守恒式校验）
  ③ **直接调 `reserve()`** 预占 5 件 → `available-5 / reserved+5`，**不变式 ①②③ 全部成立**
  ④ 库存不足 → 落 `REJECTED` 订单 + `inventory` 三字段全未变
  ⑤ 重复 `idem_key` → 返回原 `order_no`，库存只扣一次
  ⑥ 状态机枚举：合法边通过、非法边抛 `InvalidTransition`，**`PAYING → CANCELLED` 被拒**
  ⑦ `grep -rn "UPDATE inventory" backend/app/` 只命中 `services/inventory.py`
  ⑧ `init_stock(sku, 100)` → `available=100 / reserved=0 / sold=0`，守恒成立
- **附带**：`services/inventory.py` 提供 `init_stock(sku_id, total)`（`INSERT ... available=total`），供测试 fixture 与管理脚本使用。**不暴露 HTTP 接口**——库存初始化是运维动作，不是业务接口。没有它，T07 验收③ 与 T09 的并发测试都造不出初始数据。
- **未开售 SKU**：`inventory` 行不存在时视为「未开售」，返回 409 `SKU_NOT_ON_SALE`，**不落 `REJECTED` 订单**——否则「没有这条库存记录」会被记成「库存不足」，排查时误导。
- **不做**：HTTP 接口（T10）、Redis 闸门（T08）、outbox 事件（T13）

#### T08 Redis 闸门 + 投影（含重建与缺失检测）
- **依赖**：T07
- **文件**：`app/scripts/{gate.lua,project.lua,rebuild.py}`[新]、`app/services/projection.py`[新]
- **原理**：§4.4 只读闸门（`gate.lua` 零写命令）；投影写 `COMMIT` 后 best-effort 执行（`project.lua` 带 `EXISTS` 守卫）；`rebuild()` 带 version 写后校验（§4.4.4）；`rebuild_missing_loop` 每 60s 补缺失 Key（§4.4.5），lifespan 启动。
- **验收**：
  ① `gate.lua` 内 `grep -E "DECRBY|INCRBY|SET |DEL "` **无命中**（证明只读；`project.lua` 是写脚本，不在约束范围）
  ② Redis 无 Key → 闸门返回 `-1` 且请求仍成功（fail-open）
  ③ 删除全部 Key 后重启 → 启动时全量重建生效
  ④ **人为调高 Redis（100 → 150）→ 请求到达 DB 并被守卫拦截，超卖 0**（验证「误放行由 DB 兜底」）
  ⑤ 写测试断言「`COMMIT` 前 `DECRBY`」的实现会被 §4.6 ④ 检出
  ⑥ **投影写异常 → Key 被 `DEL`**，后续请求 fail-open 成功；**`DECRBY` 与 `INCRBY` 两个方向都要测**（§4.4.2）
  ⑦ **`DEL` 后执行 `project.lua` → 返回 `-1` 且 Key 仍不存在**；随后一笔真实扣减也不产生负数（回归 §4.4.2 的负数缺陷）
  ⑧ **`rebuild()` 与并发释放竞争**：rebuild 读到 `available` 后，另一事务提交释放并 `INCRBY`，断言最终 `Redis >= DB`（version 校验生效）
  ⑨ **`rebuild_missing` 补回**：手工 `DEL` 某 SKU → 手动触发一次循环 → Key 被重建，闸门恢复削峰

#### T09 并发正确性验证（核心验收）
- **依赖**：T08
- **文件**：`tests/integration/test_concurrency.py`[新]
- **原理**：用 testcontainers 起**真实 MySQL**（禁用 SQLite），`asyncio.gather` 发起真实并发。
- **验收**：
  ① **200 并发 `reserve()` 抢 100 件 → `RESERVED=100`、`REJECTED=100`、`available=0`、`reserved=100`**
     （直接调 service，不经 HTTP、不经闸门——本任务验证的是 **DB 层**并发正确性，闸门行为由 T08 独立验收）
  ② **§4.6 的不变式 ①②③ 全部成立**（④ 是 Redis 投影层，本任务不跑投影，无法求值——④ 由 T08 验收⑤/⑧ 与 T15 覆盖）
  ③ 同一用户同一幂等键并发 10 次 → 只生成 1 个订单
  ④ 多 SKU 时 A 够 B 不够 → **A 也不能被扣**（整体回滚）
  ⑤ 人为制造死锁 → 重试 1 次后成功，不出现 500

**P2 出口门**：200 并发抢 100 件超卖 0；不变式 ①②③ 成立（④ 由 T08 的验收证明）；闸门只读且有静态验证。

---

### P3 订单接口与异步｜T10–T13

#### T10 订单 HTTP 层 + 查询接口 + 订单域索引
- **依赖**：T09
- **文件**：`app/schemas/order.py`[新]、`app/routers/orders.py`[新]（`POST /orders`、`GET /orders/{no}`、`GET /orders`）
- **原理**：HTTP 层薄包装 T07 的 `reserve()`；查询走 `idx_user_created`。**状态机与预占事务在 T07 已完成，本任务不重复实现**。
- **验收**：
  ① `POST /orders` → 201，`state=RESERVED`，库存已扣
  ② 同幂等键重复提交 → 同一 `order_no`，库存不重复扣
  ③ 库存不足 → `REJECTED`（或 409），库存未变
  ④ `GET /orders/{no}` 访问他人订单 → **404**（不泄露存在性）
  ⑤ `GET /orders?page=2&size=20` 分页正确，按 `created_at DESC`
  ⑥ **灌 10 万订单 → `EXPLAIN SELECT ... WHERE user_id=? ORDER BY created_at DESC LIMIT 20` 命中 `idx_user_created`（`type=ref`，非 `ALL`），实测 < 10ms**
- **说明**：验收⑥ 是 v4 T06 验收② 的后移——`orders` 表到 T07 才建，索引验证只能在这里做。原 T10 的「状态机枚举」验收已在 T07 验收⑥ 完成，不重复。

#### T11 支付（桩）+ PAYING
- **依赖**：T10
- **文件**：`app/services/payment.py`[新]、`app/routers/orders.py`[改]
- **原理**：§5.2 + §4.5。`POST /orders/{no}/pay`：`WHERE state='RESERVED' AND expire_at > NOW()` → `PAYING` + 写 `pay_deadline`；桩回调 → **同一事务**内 `PAYING → PAID` + 库存 `reserved → sold`，任一失败整体回滚。
- **验收**：
  ① `RESERVED` + 未过期 → `PAID`，库存 `reserved-1 / sold+1`（**同一事务提交**）
  ② `PAYING` 期间再调 pay → 409
  ③ `expire_at` 已过 → 409 且状态**仍为 `RESERVED`**
  ④ 支付成功后**再跑超时关单任务不回退**
  ⑤ 不存在订单 → 404
  ⑥ **mock 让结算 `UPDATE inventory` 失败 → 订单仍 `PAYING`、库存仍 `reserved`（不是 `sold`）→ 再投一次回调 → 成功，`sold+1`**（验证同事务回滚 + 重试收敛）

#### T12 取消 + 超时关单
- **依赖**：T11
- **文件**：`app/routers/orders.py`[改]、`app/tasks/{celery_app.py,close_expired.py}`[新]、`docker-compose.yml`[改]
- **原理**：§8。取消与关单都是**同一个事务**内 `state='CANCELLED'` + 库存归还。
- **验收**：① `RESERVED` 取消 → `CANCELLED` + 库存归还 ② `PAYING` 取消 → **409 `PAYMENT_IN_PROGRESS`** ③ 超时 15 分钟 → 自动 `CANCELLED` + 库存归还 ④ 同一订单重复取消 → 200 幂等，**库存只还一次** ⑤ beat 触发两次不重复关单 ⑥ **构造「网关已成功、订单停在 `PAYING` 且 `pay_deadline` 已过」→ `pay_timeout` 重试结算成功（`PAID` + `sold+1`），不退回 `RESERVED`**

#### T13 Outbox + MQ 事件
- **依赖**：T12
- **文件**：`app/models/infra.py`[改]（追加 `outbox` / `processed_messages`；`idempotency_keys` 已在 T07）、`app/tasks/outbox_publisher.py`[新]、`app/consumers/order_events.py`[新]、`alembic/versions/0005_*.py`[新]
- **原理**：§7。业务事件（`order.paid` 等）写 outbox；publisher 后台循环 claim + publish + confirm；消费端 `INSERT IGNORE` 幂等。
  **本任务需要回改 T07/T11 的事务**：在「预占成功」「支付结算」两处事务内各加一条 `INSERT INTO outbox`（§4.2 第 6 步、§4.5 的结算事务）。这是本计划唯一一处允许修改已完成任务的场景——因为「事件与业务同事务」这条约束只有实现 outbox 时才能落地。
- **验收**：① 支付成功 → `order.paid` 事件 3s 内投递，`outbox.status='SENT'` ② **停 RabbitMQ → 下单/支付仍成功**，outbox 积压；恢复后全部补发 ③ 同一事件投 5 次 → 业务只执行 1 次 ④ `outbox.next_retry_at` 为 `NOT NULL DEFAULT`，**不指定该字段插入后能被 claim 查到** ⑤ publish 后、标记 SENT 前 `kill -9` → 重启后重发，`event_id` 不变 ⑥ **mock 让 outbox 插入失败 → 整个下单事务回滚，库存未扣**（证明事件与业务同事务）

**P3 出口门**：下单→支付→取消 全链路通；停 MQ 不影响下单；重复投递只生效一次。

---

### P4 交付｜T14–T16

#### T14 监控与健康检查
- **依赖**：T13
- **文件**：`app/core/metrics.py`[新]、`infrastructure/prometheus/`[改]、`infrastructure/grafana/`[改]、`docker-compose.yml`[改]
- **原理**：Prometheus 抓取 `/metrics`；关键指标：请求量/延迟/错误率、库存扣减成功失败数、闸门拦截率、outbox 积压、缓存命中率。
- **验收**：① Grafana 面板出数 ② `outbox_pending` 指标包含 `status <> 'SENT'` 全部（含 `FAILED`）③ 人为让闸门拒绝 100 次 → 指标可见

#### T15 Locust 压测 + 调优
- **依赖**：T14
- **文件**：`locust/locustfile.py`[新]、`docs/benchmark.md`[新]
- **原理**：§9 三场景；`catch_response=True` 显式分类（409 是预期，5xx 才是错误）。
- **验收**：① 场景 A：**超卖 = 0**、不变式 ①②③④ 成立（④ 静置 30s 后查）；订单分布满足 `RESERVED ≈ 100` 且 `RESERVED + REJECTED ≤ 总请求数`，**不断言 `REJECTED = 900`**（理由见 §9.2）；**如实记录**总请求数 / DB 实收 / 拦截率（不设拦截率门槛，理由见 §9.1）② 场景 B：P99 < 200ms，5xx < 0.1% ③ 场景 C：缓存命中率 > 90% ④ `docs/benchmark.md` 记录五个指标（§9.3）⑤ **压测后静置 30s，无 `CREATED` 残留**（证明异步收敛完整）

#### T16 文档与 CI
- **依赖**：T15
- **文件**：`README.md`[重写]、`.github/workflows/ci.yml`[改]、`.dockerignore`[新]
- **原理**：README 必须区分「已实现 / 计划中」，不再承诺未实现的功能（原项目的核心问题之一）。
- **验收**：① README 有功能状态表，每项可点击到代码 ② CI 跑 ruff + pytest + 覆盖率门槛 70% ③ `grep -ri "分布式\|exactly once"` 无命中（避免过度承诺）④ `docker compose down -v && up -d --wait` 全绿

**P4 出口门**：压测三场景达标；监控出数；CI 全绿；冷启动可用。

---

## 12. 依赖关系与关键路径

```
P0:  T01 → T02 → T03
P1:  T03 → T04 → T05 → T06
P2:  T03 → T07 → T08 → T09
P3:  T09 → T10 → T11 → T12 → T13
P4:  T13 → T14 → T15 → T16
```

**关键路径（13 个节点 / 12 跳）**：
`T01 → T02 → T03 → T07 → T08 → T09 → T10 → T11 → T12 → T13 → T14 → T15 → T16`

**可并行**：T04/T05/T06（商品与缓存）与 T07/T08/T09（库存与预占）互不依赖，只共享 T03。T07 会建 `orders` 表，但 T06 只碰 `products` / `skus`，无数据冲突。

**并行开发注意**：两分支各有一个迁移（T06 `0003`、T07 `0004`），合并时用 `alembic heads` 确认只有一个 head，必要时 `alembic merge`。若不熟悉迁移合并，就串行做：T04 → T05 → T06 合并后再开 T07。

---

## 13. 明确不做（范围外）

| 项 | 理由 |
|---|---|
| 微服务拆分 | v4 的核心决策，见 §1 |
| 分布式事务 / Saga / 2PC | 单体不需要 |
| 服务间鉴权、内部 Token | 无服务间调用 |
| 分库分表 | 单表 10 万级，无必要 |
| 延迟插件（`x-delayed-message`） | TTL + DLX 已够，且官方镜像不含该插件 |
| 真实支付网关 | 桩实现，避免引入外部依赖 |
| 物流 / 通知服务 | 不在高并发交易核心路径 |
| 商品搜索（ES） | 单表 LIKE 够用，引入 ES 收益小于成本 |
| 用户签到 / 附近商家（GEO / BitMap / HyperLogLog） | 纯数据结构练习，对「交易系统」主线无帮助 |

---

## 14. v3.4 → v4 变更对照

### 14.1 删除清单

| v3 内容 | 处置 | 原因 |
|---|---|---|
| §3.4 / §3.6 跨服务调用契约 | 删 | 无跨服务调用 |
| §3.6.1 已支付未结算的兜底窗口 | 删 | 同事务，不存在该中间态 |
| §4.1 `stock_reservation` 五张表 | 精简为 9 张表 | `order_items` 即预占明细 |
| §4.6 补偿器 | 删 | 无跨服务不一致可补偿 |
| §5.4 漂移哨兵 | 简化 | 保留投影重建，去掉哨兵复杂度 |
| §6.2 Outbox 三段式（IN_FLIGHT + lease） | 简化为两段 | 单进程无需 lease |
| §7.1 两条对称 retry 链 | 简化为一条 | 只剩业务事件 |
| §7.5 retry 发布 confirm 决策表 | 删 | 无 retry 发布路径 |
| §11 Celery 与 Publisher 职责划分 | 删 | 无冲突可能 |
| §17 版本演进对照 | 删 | v4 起重新计数 |
| v3 中与跨服务强绑定的任务（跨服务预占、补偿器、DLQ 重放、事务契约、幂等归属等） | 删或合并 | **任务数 27 → 16**，编号已重新编排，不沿用 v3 |

### 14.2 保留清单（架构无关的正确性设计）

| v3 内容 | v4 位置 | 变化 |
|---|---|---|
| 数量变更与状态迁移同事务 | §4.1 | 从「原则」变成「天然成立」 |
| Redis 只可否决不可批准 | §4.4 | 原样 |
| 守恒式更新 `available-N/reserved+N` | §4.2 | 原样 |
| 逐条断言 `affected == 1` | §4.2 | 原样 |
| 三条 SQL 不变式 | §4.6 | 原样（新增第 ④ 条投影软约束） |
| Order 8 态 + `PAYING` 禁用取消 | §5 | 原样 |
| 幂等返回语义（200 / 409 / 404） | §4.5 | 原样 |
| `next_retry_at NOT NULL` | §3 | 原样 |
| `INSERT IGNORE` 作为消费首语句 | §7.3 | 原样 |
| `docker compose down -v` 冷启动验收 | §10 | 原样 |

### 14.3 新增（v3 缺失的部分）

| 内容 | 位置 | 为什么补 |
|---|---|---|
| **缓存三兄弟**（穿透/击穿/雪崩） | §6 | v3 只做库存，商品详情完全没缓存策略 |
| **索引与慢查询治理** | T06 | 高并发项目必谈，v3 完全没提 |
| **压测五个必报指标** | §9.3 | v3 只报 QPS/P99，容易被认为「不懂测试」 |
| **模块边界静态校验** | §2.3 | `grep` 验证「只有 inventory.py 能改库存」 |

### 14.4 v4.1 修正的 7 项（全部是「按 v4 的字面写代码会踩坑」）

| # | 问题 | 位置 | 修正 |
|---|---|---|---|
| 1 | **阶段编排循环**：T06/T07/T09 要 `orders` 表，表却在 T10 建 | §11 T06/T07/T09/T10、§12 | `orders`/`order_items`/`idempotency_keys` 提前到 T07（迁移 `0004` 一次建四表）；T07 增加 `reserve()` + `transition()`；T10 缩为 HTTP 层 + 查询；T06 改商品域索引，订单索引移到 T10 验收⑥ |
| 2 | **`rebuild` 被 `INCRBY` 覆盖 → Redis 偏低 → 误拒** | §4.4.1、§4.4.4 | 恢复 version 写后校验：读 `(available, version)` → `SET` → 重读；变了重做，最多 3 次，仍变则 `DEL` |
| 3 | **裸 `DECRBY` 对缺失 Key 创建负数 → 该 SKU 永久误拒** | §4.4.2 | 改 `project.lua`：`EXISTS` 守卫，缺失返回 `-1` 不创建 |
| 4 | **释放的 `INCRBY` 失败未 `DEL` → 偏低误拒** | §4.4.2 | 明确「所有投影写失败都 `DEL`」，补方向对照表 |
| 5 | **`PAID` 与结算分事务 → 不变式 ③ 短暂违反 + 结算失败永久卡死** | §5.2、§4.5、§8 | 定死同事务；失败整体回滚，订单仍 `PAYING`；`pay_timeout` 增加「网关成功则重试结算」分支；删掉「无论结算成败都不回退」 |
| 6 | **`REJECTED = 900` 与「闸门拒绝不落库」矛盾 → 测试必然误红** | §9.2 | 改为 `RESERVED ≈ 100` + `REJECTED = 到达 DB 且不足` + `RESERVED + REJECTED ≤ 总请求`；拦截率单列指标 |
| 7 | **`DEL` 后无重建触发 → 该 SKU 永久 fail-open** | §4.4.2、§4.4.4、§8 | 新增 §4.4.5 `rebuild_missing`（每 60s 扫 `EXISTS`），lifespan 后台协程，T08 交付 |

**这 7 项的共同点**：都不是架构问题，而是「照 v4 的字面写代码，跑起来会错」的执行细节。v4 的架构决策（单体、MySQL 权威、Redis 只读闸门）一条都没动。

**迁移编号因此顺移**：`0001` users / `0002` products+skus / `0003` 商品索引 / `0004` 交易四表 / `0005` outbox+processed。共 5 个迁移，单 head。

---

## 15. 已决策事项

| 编号 | 决策 | 取值 |
|---|---|---|
| D1 | 架构 | **模块化单体**（v4 核心变更） |
| D2 | 主键 | 保留 UUID `CHAR(32)` |
| D3 | 下单方式 | **同步**（Redis 闸门削峰，非 MQ 异步） |
| D4 | 消息语义 | at-least-once + 消费幂等，**不承诺恰好一次** |
| D5 | 预占超时 | 15 分钟 |
| D6 | 支付死线 | 90 秒（**必须 < 15 分钟**，见 §5.2） |
| D7 | 支付实现 | 桩接口，不接真实网关 |
| D8 | 缓存击穿 | 互斥锁（不用逻辑过期，见 §6.2） |
| D9 | user-service | 代码搬迁并入单体，31 测试为保护网 |

---

## 16. 下一步

1. **本文件为最终版计划，不再进行第 6 轮修订。** 后续只在「执行任务时发现计划错误」的情况下修改。v4.1 的 7 项修正（§14.4）属于这一类——它们是执行层缺陷，不是设计变更。
2. 从 **T01** 开始，每任务交付「改动文件 + 验收命令 + 实测输出」，出口门不过不进下一阶段。
3. **P0 的第一道门**：`docker compose down -v && up -d --wait` 后不做任何手工操作，`/health/ready` 返回 200。
4. **P2 的第一道门**（最关键）：200 并发抢 100 件，超卖 0，四条不变式成立。这一条过了，核心设计就成立；不过，就回来改 §4。
5. **未开始执行 T01，未修改任何业务代码。**
