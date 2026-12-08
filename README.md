# 高并发交易系统（模块化单体）

[![CI](https://github.com/AyQx1205/XiongQiongZhouBian/actions/workflows/ci.yml/badge.svg)](https://github.com/AyQx1205/XiongQiongZhouBian/actions/workflows/ci.yml)

一个**限量发售**场景的电商后端：100 件库存、上千人同时抢，保证不超卖、
不少卖，并且能说清楚每一步为什么这么写。

技术栈：Python 3.12 / FastAPI / MySQL 8 / Redis / SQLAlchemy 2.0 / Alembic。

> 项目最初是 6 个微服务的骨架，后因跨服务一致性成本远高于收益，改为**单体**。
> 所有服务边界收敛到 `backend/app` 内的模块边界，用代码约定而非网络调用隔离。
> 微服务的旧实现已从工作区移除，需要时可以从 git 历史（`fef6ebb` 之前）找回。

## 快速开始（本机）

前置：MySQL 8（3306）、Redis（6379）。RabbitMQ 从 v5 M1（outbox）起需要。

```bash
# 1. 建虚拟环境并装依赖
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r backend/requirements.txt   # Windows
# source .venv/bin/activate && pip install -r backend/requirements.txt  # macOS/Linux

# 2. 配置（把 CHANGE_ME 换成你的 MySQL 密码）
cp backend/.env.example backend/.env

# 3. 建库 + 建表
cd backend
../.venv/Scripts/python.exe -m scripts.init_db
../.venv/Scripts/python.exe -m alembic upgrade head

# 4. 启动
../.venv/Scripts/python.exe -m uvicorn app.main:app --reload --port 8000
```

验证：

```bash
curl localhost:8000/health          # 200，只探进程
curl localhost:8000/health/ready    # 200，探 MySQL + 迁移
curl localhost:8000/health/degraded # 200，探 Redis / RabbitMQ（软依赖）
curl localhost:8000/metrics         # 200，Prometheus 指标（text/plain）
```

接口文档：<http://localhost:8000/docs>

## 常用命令

```bash
cd backend
../.venv/Scripts/python.exe -m pytest -q              # 全部测试
../.venv/Scripts/python.exe -m pytest tests/unit -q   # 只跑不依赖 DB 的
../.venv/Scripts/python.exe -m alembic upgrade head
../.venv/Scripts/python.exe -m alembic downgrade -1
../.venv/Scripts/python.exe -m alembic revision --autogenerate -m "描述"
```

Linux / CI 上装了 `make` 的话，根目录有等价的 `make db-init / migrate / test`；
`make check` 与 CI 门禁完全一致（`make setup` 里的解释器路径是 Windows 的）。

## 可观测性

应用在 `/metrics` 暴露 Prometheus 文本格式，不挂 `/api/v1`（抓取路径不该跟
业务 API 一起升版本），也不进 OpenAPI。

| 指标 | 类型 | 标签 | 说明 |
|---|---|---|---|
| `http_requests_total` | counter | `method` `path` `status` | 请求量 / 错误率 |
| `http_request_duration_seconds` | histogram | `method` `path` | 延迟分位，桶边界贴着 200ms 设 |
| `http_requests_in_progress` | gauge | — | 在途数，比 QPS 更早暴露连接池打满 |
| `stock_operations_total` | counter | `op` `result` | `reserve`/`release`/`settle` × `ok`/`insufficient`/`missing`/`replay`/`conflict`/`invalid` |
| `stock_gate_decisions_total` | counter | `decision` | `pass`/`reject`/`fail_open` |
| `cache_lookups_total` | counter | `state` | `hit`/`miss`/`null`/`error` |
| `outbox_pending` | gauge | `status` | PENDING/SENT/FAILED 的行数，relay 积压一眼可见 |
| `outbox_enqueued_total` | counter | `event_type` | 入队量；持续增长而 SENT 不动 = relay 或 broker 有问题 |
| `outbox_published_total` | counter | `result` | `sent`/`retry`/`failed`，`retry` 涨说明 broker 不稳 |
| `consumer_events_total` | counter | `queue` `result` | `ok`/`duplicate`/`failed`/`invalid`，`failed` 涨 = 有消息进 DLQ |
| `db_pool_checked_out` | gauge | — | 借出的连接数；接近 `size + overflow` 时请求开始排队 |
| `db_pool_size` / `db_pool_overflow` | gauge | — | 连接池容量与溢出，解释「P99 高但 CPU 低」 |

三个容易写错的地方，代码里都有对应注释：

1. **`path` 标签必须是路由模板**（`/api/v1/orders/{order_no}`）。写原始 URL
   的话，一个订单一条时间序列，压测十分钟能把 TSDB 打爆。
2. **命中率按「业务查询」计，不按 Redis 调用计**。`get_detail` 有双重检查和
   抢占等待，按调用次数记会让分母虚大好几倍。
3. **`fail_open` 与 `pass` 分开**。合并之后闸门失效在面板上看起来像「一切正常」。

起监控栈：

```bash
docker compose up -d prometheus grafana
# Prometheus  http://localhost:9090
# Grafana     http://localhost:3000  （匿名只读，无需登录）
```

Grafana 的数据源与面板都由 `infrastructure/grafana/provisioning/` 自动装载，
面板定义在 `infrastructure/grafana/dashboards/ecommerce-overview.json`。
UI 上的修改不会写回文件（`allowUiUpdates: false`）——面板的唯一真相是仓库。

只用本机进程跑应用、监控起容器时，把 `prometheus.yml` 里的 target 改成
`host.docker.internal:8000`（compose 里已加 `host-gateway`）。

## 目录结构

```
backend/
├── app/
│   ├── core/              # 异常、结构化日志、健康检查、Prometheus 指标
│   ├── models/            # ORM：用户 / 商品 / 库存 / 订单 / outbox / 虚拟道具 / 限购 / 盲盒
│   ├── schemas/           # Pydantic 请求响应
│   ├── repositories/      # 数据访问，只拼 SQL 不含业务判断
│   ├── services/          # 业务逻辑 + 事务边界
│   ├── tasks/             # Celery：超时关单 / 支付超时 / outbox relay
│   ├── consumers/         # AMQP 消费者（order.paid）
│   ├── routers/           # HTTP 层
│   └── main.py
├── alembic/versions/      # 0001 users → 0008 盲盒（用户/商品/交易/outbox/虚拟道具/限购）
├── scripts/               # init_db / seed_* / import_codes / replay_draws
└── tests/{unit,integration}
docs/perf.md               # 十万级数据下的索引与耗时证据
infrastructure/            # mysql 初始化 SQL、prometheus 抓取配置、grafana 面板
```

## 分层约定

| 层 | 能做 | 不能做 |
|---|---|---|
| `routers` | 解析参数、调 service、返回 schema | 写 SQL、开事务 |
| `services` | 业务规则、状态机、事务边界 | 拼 SQL、碰 HTTP 状态码 |
| `repositories` | 查询拼装、`flush()` | 业务判断、`commit()` |
| `models` | 表结构、关系 | 任何逻辑 |

事务边界 = 请求边界：`get_db` 在正常返回后 `commit`、异常时 `rollback`。
service 只 `flush()`，不自己 `commit()`（T07 的预占事务是例外，它需要显式控制）。

**投影为什么由 `session.info` 上的回调驱动**：Redis 库存投影必须在 `COMMIT`
**之后**写，否则回滚会把投影写低、闸门开始误拒有货的 SKU。但路由层拿不到
「提交完成」这一刻——事务边界在 `get_db` 里。所以 service 用
`register_after_commit()` 登记回调，`get_db` 提交成功后统一执行（单个失败只告警）。

## 当前进度

| 阶段 | 任务 | 状态 |
|---|---|---|
| P0 基座 | T01 基础设施、T02 用户模块、T03 公共基座 | ✅ |
| P1 商品与缓存 | T04 商品/SKU、T05 缓存三件套、T06 索引 | ✅ |
| P2 库存与预占 | T07 交易模型、T08 Redis 闸门、T09 并发验证 | ✅ |
| P3 订单与异步 | T10 订单接口、T11 支付桩、T12 取消与超时关单 | ✅ |
| P3 订单与异步 | T13 Outbox + MQ 事件（v5 M1） | ✅ |
| P3 订单与异步 | v5 M3 虚拟道具（码池 / 发码 / 核销） | ✅ |
| P3 订单与异步 | v5 M4 限购与地址风控 | ✅ |
| P3 订单与异步 | v5 M5 盲盒抽盒 | ✅ |
| P3 订单与异步 | v5 M2 最小 RBAC（管理动作 + 用户详情） | ✅ |
| P4 监控与压测 | v5 M6 压测 / 告警 / 演练 / 演示 | ✅ |
| P4 监控与压测 | T14 监控与健康检查 | ✅ |
| P4 监控与压测 | T15 压测、T16 文档与 CI | ✅ CI 在 M0，压测/文档在 M6 |

测试：**258 passed / 4 skipped**（42 单元 + 220 集成）。本地没起 RabbitMQ 时，
broker 相关用例会自动 skip；CI 里有 service 容器，会实跑。
核心验收 **200 并发抢 100 件，成交 100、超卖 0**。

质量门禁（`.github/workflows/ci.yml`，本地等价命令 `make check`）：
`ruff check` → `ruff format --check` → `alembic upgrade head && alembic check`
→ `pytest -q`。迁移与模型的漂移、格式、静态检查、全部测试都在 CI 里强制。

> M1 的 outbox 已落地：支付成功事件与订单同事务写入，由 relay 每 5s 投递，
> 消费者按 `(consumer, event_id)` 幂等处理，失败进 `<queue>.dlq`。
> `/metrics` 里的 `outbox_pending`、`outbox_published_total`、
> `consumer_events_total` 会直接反映积压与消费结果。

## 事件流（M1）

```
POST /orders/{no}/pay
   └─ settle() 事务：PAYING→PAID + reserved→sold + INSERT outbox(PENDING)
                                   │ commit
                                   ▼
                       relay（celery beat，每 5s）
                 SELECT ... FOR UPDATE SKIP LOCKED
                 → AMQP publish（publisher confirms）
                 → status=SENT / 失败退避重试 / 5 次后 FAILED
                                   │
                                   ▼
              exchange: ecommerce.events（topic, durable）
                                   │ routing_key = order.paid
                                   ▼
              queue: q.order.paid（durable, x-dead-letter→q.order.paid.dlq）
                                   │
                                   ▼
         consumer（python -m app.consumers.order_paid）
         去重 → handler → 写 processed_events → ack；异常 → nack → DLQ
```

本地跑通这条链路（三个终端）：

```bash
make mq          # 只起 RabbitMQ 容器（本机 MySQL/Redis 已在跑）
make worker      # Celery worker：执行 relay / 定时扫描
make beat        # Celery beat：每 5s 触发 relay
make consumer    # 事件消费者（前台运行）
```

不想起状态机时，也可以手工触发一次：`make task-relay`。

## 虚拟道具（M3）

虚拟道具的库存不是数量而是**序列号**：码池导入时只存 `sha256(pepper:code)`，
发码时按 `UNUSED` 顺序取 N 个并原子改成 `ISSUED`，核销时 `ISSUED → REDEEMED`。
「不超发」由 `code_hash` 唯一约束保证，「不重发」由 `virtual_deliveries` 主键
保证，「不双花」由锁定读保证——三者都不依赖业务代码里的 if。

```bash
# 1. 给某个 SKU 导入码池（一行一个码）
make codes-import SKU=<sku-uuid> FILE=./codes.txt NAME="限定皮肤"

# 2. 正常下单支付后，order.paid 消费者自动发码
# 3. 用户核销
curl -X POST localhost:8000/api/v1/codes/redeem \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"code":"XXXX-XXXX"}'
```

| 接口 | 说明 |
|---|---|
| `POST /api/v1/codes/redeem` | 一次性核销；码不存在/不是你的 → 404，已使用/未发放 → 409，超频 → 429 |

实现位置：`services/virtual.py`（发码/核销/导入）、`consumers/order_paid.py`
（支付事件消费者）、`scripts/import_codes.py`（CLI）。

## 限购与地址风控（M4）

```jsonc
// POST /api/v1/orders
{
  "items": [{"sku_id": "...", "qty": 2}],
  "address": "北京市朝阳区..."   // 可选；只存 sha256(pepper:规范化地址)
}
```

- **限购**：`products.max_per_user`（按商品聚合所有 SKU）。下单事务里先累加
  `user_purchase_stats`、再回读校验，超限抛 409 并整单回滚；取消/超时关单
  会把额度还回去。Redis 里 `limit:{product}:{user}` 只做前置拒绝，回写在
  `COMMIT` 之后，挂了 fail-open。
- **风控**：同一 `address_hash` + 同一商品 + 30 天内 ≥3 个**其他账号**下单，
  第 4 个账号被拒绝（`RISK_ADDRESS_LIMIT`）。阈值与窗口在 `config.py` 可调。
  这是启发式规则，宁可误伤家庭用户，也不放黄牛批量下单；接人工审核时把
  “拒绝”换成“进队列”即可。

**为什么先占用再校验**：并发下「读-判断-写」会让两个请求同时看到旧值；
先累加再回读，只有一个能读到 `qty <= limit`，另一个整单回滚。和库存扣减
是同一个模式。

## 权限（M2）

最小 RBAC：`users.role` 只有 `USER` / `ADMIN` 两档，管理员由运维命令授予
（没有自助升级入口）。

```bash
cd backend
python -m scripts.grant_admin --email admin@example.com           # 授予
python -m scripts.grant_admin --email admin@example.com --revoke  # 撤销
```

| 接口 | 权限 |
|---|---|
| `POST /products`、`PATCH /products/{id}`、`POST /products/{id}/skus` | 仅 `ADMIN` |
| `GET /users/{id}` | 本人或 `ADMIN`；他人返回 404（不泄露 id 是否存在） |
| 下单 / 支付 / 开盒 / 核销 | 登录用户 |

角色**每请求从数据库读取**，而不是塞进 JWT：token 签发后角色被降级时，
旧 token 不应该继续拥有管理权限。

## 盲盒（M5）

```bash
# 1. 配置款式：名称:稀有度:权重:总数（概率 = 权重 / 权重和）
python -m scripts.seed_blindbox --product <uuid> --sku <uuid> \
  --variant "常规款:COMMON:70:70" \
  --variant "稀有款:RARE:25:25" \
  --variant "隐藏款:HIDDEN:5:5"

# 2. 概率公示
curl localhost:8000/api/v1/products/<uuid>/odds

# 3. 下单 → 支付 → 开盒（支付前 revealed=false）
curl localhost:8000/api/v1/orders/<order_no>/box -H "Authorization: Bearer $TOKEN"

# 4. 复盘任意一笔抽盒：用落库的 seed 复算首抽
python -m scripts.replay_draws --order <order_no>
```

| 规则 | 实现 |
|---|---|
| 结果不可预测 | `seed = HMAC(draw_seed_secret, order_no:sku:seq)`，客户端拿不到密钥 |
| 同单同结果 | seed 与结果都落库，重复查询不会重抽 |
| 支付后才可见 | 预占时抽并落库，`/box` 在 `state != PAID` 时只返回 `revealed=false` |
| 售罄重抽 | 首抽按全量权重；命中款售罄则从有库存款按权重顺延，`fallback_attempts` 留痕 |
| 两层守恒 | `sum(box_variants.available) == inventory.available`，取消/超时两边一起还 |
| 可审计 | 每次抽盒记录 seed、权重快照、概率版本，`replay_draws` 可复算 |

## 压测、演练与演示（M6）

```bash
# 压测（独立库 + 独立端口；详见 docs/perf-load.md）
make loadtest-prepare LOAD_BASE=http://127.0.0.1:8010
make loadtest-flash   LOAD_BASE=http://127.0.0.1:8010 CONCURRENCY=200
make loadtest-read    LOAD_BASE=http://127.0.0.1:8010 CONCURRENCY=10

# 故障演练（需要 Docker；用系统 Python 执行，原因见 docs/runbook.md §9）
make chaos SCENARIO=rabbit-down
make chaos SCENARIO=redis-down

# 五分钟业务演示（需要服务已在 8000 运行）
make demo
```

**200 并发抢 100 件**的实测：成交 100、被拒 100、超卖 0，库存守恒
`0/100/0`（available/reserved/sold），吞吐约 97 req/s，p99 1.83s；
瓶颈是「每个成功/被拒订单各一次 durable commit」，不是连接数。
读路径（缓存命中 + 列表）10 并发下 p50 29ms、p99 312ms。完整数据与
瓶颈分析见 `docs/perf-load.md`；告警与处置见 `docs/runbook.md`。

演练判据：依赖停止期间 `/health/ready` 始终 200、`/health/degraded` 变红；
Redis 停止时商品接口仍从 DB 返回 200；恢复后自动回绿。

## 已实现的机制

| 机制 | 位置 | 一句话说明 |
|---|---|---|
| 库存守恒 | `models/inventory.py` + DB CHECK | `available + reserved + sold = total`，绕过代码也改不坏 |
| 原子扣减 | `services/inventory.py` | 单条 `UPDATE ... WHERE available >= N`，无锁无窗口 |
| 只读闸门 | `scripts/gate.lua` | 零写命令，否决即终局；`FLUSHALL` 不影响正确性 |
| 投影重建 | `services/projection.py` | 写后校验 `version`，防 SET 覆盖并发 `INCRBY` |
| 空值兜底 | `scripts/project.lua` | `EXISTS` 守卫，不把缺失 Key 写成负数 |
| 幂等下单 | `services/order.py` + `Idempotency-Key` | DB 唯一键兜底，冲突返回原订单；重放 200、新建 201 |
| 事务性 Outbox | `services/outbox.py` + `tasks/relay.py` | 事件与业务同事务；`SKIP LOCKED` + 租约认领，confirm 后才标 SENT |
| 幂等消费 | `consumers/base.py` | `(consumer, event_id)` 去重；handler 失败 nack 进 DLQ，不在消费者里死循环 |
| 失败退避 | `tasks/relay.py` | 1/2/4/8s 指数退避，5 次后 `FAILED` 等人工，而不是无限重试 |
| 序列号池 | `services/virtual.py` | 虚拟道具不超发由 `code_hash` 唯一约束保证，不靠计数器 |
| 发码幂等 | `virtual_deliveries` | `(order_no, sku_id)` 主键，重投/重试只发一批 |
| 一次性核销 | `services/virtual.py` | `FOR UPDATE` 锁定读 + `ISSUED→REDEEMED`，并发第二个请求 409 |
| 核销限流 | `core/ratelimit.py` | Redis 固定窗口 10 次/分钟；Redis 挂时 fail-open |
| 每人限购 | `services/limit.py` | 先占用再回读校验，超限整单回滚；取消/超时归还额度 |
| 同地址风控 | `services/limit.py` | 地址只存哈希；同地址 + 同商品 30 天内 ≥3 个账号 → 拒绝 |
| 限购缓存 | `PurchaseLimitGate` | Redis 只做前置拒绝，数据库是最终裁决；提交后才回写 |
| 最小 RBAC | `dependencies.require_admin` | 商品/SKU 写接口仅管理员；用户详情本人或管理员，他人 404 |
| 确定性抽盒 | `services/blindbox.py` | `HMAC(secret, order_no:sku:seq)`，同单同结果，客户端不可预测 |
| 概率审计 | `box_draws` | 落 seed / 权重快照 / fallback_attempts，`replay_draws` 可复算 |
| 两层库存 | `box_variants` + `inventory` | 盒子数与款式数同事务增减，取消时一起归还 |
| 状态机 | `services/order.py` | 条件更新，`PAYING→CANCELLED` 被禁止 |
| 缓存三件套 | `services/cache.py` | 空值缓存 / 互斥锁 / TTL 抖动，Redis 挂了直查 DB |
| 提交后投影 | `database.register_after_commit` | 投影只在 `COMMIT` 成功后写，回滚不影响 Redis |
| 越权保护 | `routers/orders.py` | 他人订单返回 404 而不是 403，不泄露存在性 |
| 指标埋点 | `core/metrics.py` | `path` 用路由模板防时间序列爆炸；`/metrics` 不自统计 |
| 两级健康检查 | `core/health.py` | `ready` 只看硬依赖；`degraded` 用真实 AMQP 握手（Docker 端口代理会骗过 TCP 探测） |

## 设计文档

- `PLAN.md` —— 架构决策、数据模型、状态机、任务拆解
- `PLAN_V5.md` —— v5 增量计划：outbox / 虚拟道具 / 限购 / 盲盒 / 压测
- `docs/perf.md` —— 索引与查询性能的实测数据
- `docs/perf-load.md` —— 并发压测：守恒校验、延迟基线、瓶颈分析
- `docs/runbook.md` —— 告警 → 处置对照、常见故障、演练与演示
- `docs/demo.md` —— 五分钟演示脚本与讲解点
- `PROJECT_AUDIT.md` —— 对原始仓库的源码审计

## Docker

`docker-compose.yml` 编排 9 个容器：mysql / redis / rabbitmq / prometheus /
grafana / app / celery-worker / celery-beat / consumer。
当前 Windows 环境下 Docker Desktop 的端口转发依赖 `wsl.exe`，被安全策略拦截，
宿主机端口建不起来，所以开发走本机进程。容器内通信是正常的。
