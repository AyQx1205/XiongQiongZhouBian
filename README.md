# 游戏周边限量发售平台

[![CI](https://github.com/AyQx1205/XiongQiongZhouBian/actions/workflows/ci.yml/badge.svg)](https://github.com/AyQx1205/XiongQiongZhouBian/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

一个面向**游戏周边限量发售**场景的后端：手办、盲盒、虚拟道具在同一套交易内核上
完成「限量、防超卖、防黄牛、支付后发码/开盒」的完整闭环。

项目是**模块化单体**（Python / FastAPI），按用户、商品、库存、订单划分领域模块；
在此之上提供事务性 Outbox、虚拟道具序列号池、商品维度限购与盲盒抽盒能力。

> 项目最初是 6 个微服务的骨架，后因跨服务一致性成本远高于收益，收敛为单体。
> 微服务的旧实现已从工作区移除，需要时可从 git 历史（`fef6ebb` 之前）找回。
> 设计与决策记录见 [PLAN.md](PLAN.md) 与 [PLAN_V5.md](PLAN_V5.md)。

## 目录

- [项目简介](#项目简介)
- [功能特性](#功能特性)
- [技术栈](#技术栈)
- [系统架构](#系统架构)
- [核心流程](#核心流程)
- [关键设计](#关键设计)
- [项目结构](#项目结构)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [环境变量](#环境变量)
- [API 一览](#api-一览)
- [后台任务与消息](#后台任务与消息)
- [测试](#测试)
- [压测与故障演练](#压测与故障演练)
- [Docker 部署](#docker-部署)
- [可观测性](#可观测性)
- [已知限制与后续规划](#已知限制与后续规划)
- [文档索引](#文档索引)
- [License](#license)

## 项目简介

限量发售的难点不在于「把商品放进购物车」，而在于**并发下的库存与状态一致性**：

- 100 件库存、上千人同时下单，如何保证不超卖、不少卖；
- 客户端超时重试时，如何保证同一请求只产生一个订单；
- 支付成功之后，如何保证虚拟道具/兑换码一定发出去、且只发一次；
- 盲盒的「抽到了什么」如何做到服务端可复算、用户可信；
- 依赖（Redis / RabbitMQ）故障时，哪些能力可以降级、哪些必须拒绝。

项目围绕这些问题实现了一套可验证的交易内核，并用 262 个自动化用例、Prometheus
指标与告警、压测脚本、故障演练脚本把「为什么这么设计」落到了可执行的证据上。

**当前状态**：v5 计划的功能已全部落地，CI 通过；生产化还差的项见
[已知限制与后续规划](#已知限制与后续规划)。

## 功能特性

| 领域 | 能力 |
|---|---|
| 用户与权限 | 注册、登录（JWT）、`USER`/`ADMIN` 两档角色；商品写接口仅管理员，用户详情仅本人或管理员 |
| 商品 | SPU/SKU 建模、分页列表、详情缓存（空值/互斥锁/TTL 抖动）、上下架 |
| 库存 | 单条条件 `UPDATE` 原子扣减、数据库守恒 `CHECK`、Redis 只读闸门、提交后投影与重建 |
| 订单 | 幂等下单、8 态状态机、两段式支付、取消/超时关单、订单查询与分页 |
| 限购与风控 | 商品维度每人限购（先占用再回读）、取消归还额度、Redis 前置预检、同地址多账号拦截 |
| 虚拟道具 | 兑换码池导入、支付事件异步发码、一次性核销、核销限流 |
| 盲盒 | 款式/稀有度/权重、概率公示、确定性抽盒、支付后揭示、抽盒记录可复盘 |
| 消息可靠性 | 事务性 Outbox、relay 租约认领、publisher confirms、指数退避、幂等消费、DLQ |
| 可观测性 | 三级健康检查、Prometheus 指标、11 条告警规则、Grafana 面板、结构化 JSON 日志 |
| 工程化 | Alembic 迁移 + 漂移检查、262 个用例、Ruff、GitHub Actions、压测与故障演练脚本 |

## 技术栈

| 类别 | 技术 | 用途 |
|---|---|---|
| 语言 | Python 3.12+（支持 3.12–3.13） | 运行环境 |
| Web 框架 | FastAPI + Uvicorn | HTTP 接口、OpenAPI 文档 |
| ORM / 驱动 | SQLAlchemy 2.0（async）+ asyncmy | 异步数据访问 |
| 数据库 | MySQL 8 | 交易数据的唯一权威来源 |
| 缓存 | Redis 7（redis-py asyncio） | 库存闸门、投影、商品缓存、限流 |
| 消息队列 | RabbitMQ + aio-pika | `order.paid` 业务事件 |
| 异步任务 | Celery（Redis broker） | 超时关单、支付超时、Outbox relay |
| 迁移 | Alembic | 版本化建表与漂移检查 |
| 配置 | pydantic-settings | `.env` 与环境变量 |
| 认证 | python-jose（JWT）+ bcrypt | 登录与令牌 |
| 监控 | prometheus-client | `/metrics` 指标 |
| 测试 | pytest + pytest-asyncio + httpx | 单元与集成测试 |
| 质量 | Ruff | lint 与格式化 |
| 部署 | Docker / Docker Compose | 9 个容器编排 |

## 系统架构

```mermaid
flowchart LR
    Client["客户端 / Swagger UI"] -->|HTTP| API["FastAPI 应用"]

    subgraph App["应用进程（模块化单体）"]
        API --> Services["service 层"]
        Services --> Repos["repository 层"]
    end

    Repos --> MySQL[(MySQL 8)]
    Services --> Redis[(Redis)]
    Services -->|事务内写 outbox| MySQL

    Relay["Celery relay"] -->|SKIP LOCKED 认领| MySQL
    Relay -->|publish + confirm| MQ[(RabbitMQ)]
    MQ --> Consumer["消费者 order.paid"]
    Consumer --> MySQL

    Worker["Celery worker / beat"] --> MySQL
    Prometheus["Prometheus"] -->|抓取 /metrics| API
    Grafana["Grafana"] --> Prometheus
```

### 模块职责

| 模块 | 职责 |
|---|---|
| `app/routers` | HTTP 参数解析、依赖注入、响应模型 |
| `app/services` | 业务规则、状态机、事务边界 |
| `app/repositories` | 查询拼装与 `flush()`，不含业务判断 |
| `app/models` | ORM 表结构、关系与约束 |
| `app/tasks` | Celery 定时任务与 Outbox relay |
| `app/consumers` | RabbitMQ 消费者与幂等去重 |
| `app/core` | 异常、日志、健康检查、指标、限流、事件信封 |

调用方向是单向的：`routers → services → repositories/models`，service 不碰 HTTP
状态码，repository 不写业务规则。

## 核心流程

### 下单预占

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant A as FastAPI
    participant R as Redis
    participant D as MySQL

    C->>A: POST /api/v1/orders（Idempotency-Key）
    A->>D: 按幂等键查已存在订单
    Note over A,D: 命中则直接返回原单（重放不再过闸门）
    A->>R: 限购预检（只读）
    A->>R: 库存闸门 EVALSHA
    A->>D: 开启事务
    Note over A,D: 价格快照 / 地址风控 / 限购占用 / 订单与明细 / 条件扣库存 / 盲盒抽款 / 状态机
    D-->>A: COMMIT
    A->>R: after-commit 写库存投影与限购计数
    A-->>C: 201 RESERVED
```

### 支付与事件投递

```mermaid
sequenceDiagram
    autonumber
    participant C as 客户端
    participant A as FastAPI
    participant D as MySQL
    participant R as Celery relay
    participant Q as RabbitMQ
    participant S as 消费者

    C->>A: POST /orders/{no}/pay
    A->>D: RESERVED → PAYING（提交，形成可扫描的中间态）
    A->>D: PAYING → PAID + reserved → sold + 写 outbox
    D-->>A: COMMIT
    R->>D: 认领 PENDING（SKIP LOCKED + 60s 租约）
    R->>Q: publish（publisher confirm）
    R->>D: 标记 SENT
    Q->>S: order.paid
    S->>D: 发放虚拟道具（发放记录幂等）
```

盲盒在下单事务内完成抽款并落库，支付后通过
`GET /orders/{no}/box` 揭示；取消/超时会同时归还 SKU 与款式两层库存。

## 关键设计

- **事务边界 = 请求边界**：`get_db` 统一 `commit/rollback`；Redis 投影与限购计数
  通过 `register_after_commit` 在提交后执行，回滚不会污染缓存。
- **不超卖靠一条 SQL**：`UPDATE inventory SET available = available - N
  WHERE sku_id = ? AND available >= N`，判断与扣减同一条语句完成；数据库再用
  `CHECK (available + reserved + sold = total)` 兜底。
- **闸门只读、投影只在提交后写**：Redis 只用于削峰，否决即终局；投影保证
  `Redis >= MySQL.available`，重建时用 `version` 写后校验防止覆盖并发归还。
- **幂等重放先于闸门**：售罄后客户端重试仍能拿回原订单；被拒订单重放返回 409
  而不是伪装成 200。
- **事务性 Outbox**：事件与业务写在同一事务；relay 用租约认领 + publisher
  confirms，失败指数退避，超过上限置 `FAILED`；消费端按 `(consumer, event_id)`
  去重，失败进 `<queue>.dlq`。
- **限购按商品聚合**：先累加再回读校验，超限整单回滚；取消/超时归还额度，
  避免「点错一次永久少买一件」。
- **虚拟道具用序列号池**：`code_hash` 唯一约束保证不超发，`virtual_deliveries`
  主键保证不重发，核销用锁定读保证不双花；兑换码只存哈希。
- **盲盒确定性随机**：`seed = HMAC(secret, order_no:sku:seq)`，同一订单任何时刻
  复算一致；抽盒记录保存 seed、权重快照与概率版本，`scripts/replay_draws.py`
  可复盘。
- **软依赖 fail-open、硬依赖 fail-closed**：Redis/ RabbitMQ 故障时降级运行（直查
  DB、跳过削峰），MySQL 或迁移未就绪则 readiness 返回 503。

## 项目结构

```text
backend/
├── app/
│   ├── core/            # 异常、JSON 日志、健康检查、指标、限流、事件信封
│   ├── models/          # ORM：用户/商品/库存/订单/outbox/虚拟道具/限购/盲盒
│   ├── schemas/         # Pydantic 请求响应
│   ├── repositories/    # 数据访问
│   ├── services/        # 领域逻辑与事务
│   ├── routers/         # HTTP 接口
│   ├── tasks/           # Celery：关单、支付超时、outbox relay
│   ├── consumers/       # AMQP 消费者（order.paid）
│   ├── scripts/         # Lua 脚本（闸门/投影/限流）+ 投影重建 CLI
│   └── main.py
├── alembic/versions/    # 0001 users → 0009 user role
├── scripts/             # init_db / seed_* / import_codes / replay_draws / grant_admin / chaos
├── loadtest/            # 抢购与读多压测脚本（Python）+ k6 场景
├── tests/{unit,integration}
├── Dockerfile
├── pyproject.toml
├── requirements.txt / requirements-dev.txt
docs/                    # 性能、压测、runbook
infrastructure/          # MySQL 初始化、Prometheus 规则、Grafana 面板
.github/workflows/ci.yml
PLAN.md / PLAN_V5.md / PLAN_REVIEW.md / PROJECT_AUDIT.md
docker-compose.yml
Makefile
```

## 环境要求

| 依赖 | 版本 / 说明 |
|---|---|
| Python | 3.12 或 3.13（`pyproject.toml` 限制 `<3.14`） |
| MySQL | 8.0+（本地或容器） |
| Redis | 7.x（本地或容器） |
| RabbitMQ | 4.x（只跑单元测试/商品接口时可暂不启动；broker 用例会跳过） |
| Docker | 可选，用于一键启动依赖或整套服务 |

## 快速开始

### 1. 克隆与安装依赖

```bash
git clone git@github.com:AyQx1205/XiongQiongZhouBian.git
cd XiongQiongZhouBian

python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
# source .venv/bin/activate

pip install -r backend/requirements.txt -r backend/requirements-dev.txt
```

### 2. 配置环境变量

```bash
cp backend/.env.example backend/.env
# Windows: copy backend\.env.example backend\.env
```

编辑 `backend/.env`，至少把 `DATABASE_URL` / `TEST_DATABASE_URL` 中的 `CHANGE_ME`
换成真实 MySQL 密码。完整字段见[环境变量](#环境变量)。

### 3. 建库、迁移

```bash
cd backend
python -m scripts.init_db        # 创建 ecommerce / ecommerce_test
python -m alembic upgrade head   # 应用 0001–0009
```

### 4. 启动

```bash
cd backend
python -m uvicorn app.main:app --reload --port 8000
```

验证：

```bash
curl http://127.0.0.1:8000/health          # 200，进程存活
curl http://127.0.0.1:8000/health/ready    # 200，MySQL + 迁移就绪
curl http://127.0.0.1:8000/health/degraded # 200，Redis / RabbitMQ 体检
```

接口文档：<http://127.0.0.1:8000/docs>

### 使用 Makefile（可选）

```bash
make env db-init migrate dev   # 准备环境、建库、迁移、启动
make test                      # 全部测试
make check                     # 与 CI 一致：lint + 格式 + 迁移漂移 + 测试
```

> `make setup` 只安装运行期依赖，且路径按 Windows 的 `.venv/Scripts` 编写；
> 需要跑测试时先安装 `backend/requirements-dev.txt`。`make check` 里的
> `alembic check` 要求开发库已迁移到最新版本。

### 使用 Docker Compose（可选）

```bash
cp .env.example .env    # 根目录，供 compose 插值
docker compose up -d --wait
docker compose ps
```

容器启动时 app 会先执行 `alembic upgrade head`，再启动 uvicorn。

## 环境变量

`backend/.env.example` 是本地开发的最小集合；其余可调参数在
[`backend/app/config.py`](backend/app/config.py) 中定义。

| 变量 | 必需 | 说明 |
|---|---|---|
| `DATABASE_URL` | 是 | 主库连接串，`mysql+asyncmy://user:pass@host:3306/ecommerce?charset=utf8mb4` |
| `TEST_DATABASE_URL` | 测试时 | 测试库连接串，集成测试会自行建库/建表 |
| `REDIS_URL` | 是 | 业务缓存与库存投影，建议独立 DB（示例用 `/1`） |
| `CELERY_BROKER_URL` | 是 | Celery broker，建议 `/0`，与业务缓存分库 |
| `RABBITMQ_URL` | 事件链路 | AMQP 连接串，`amqp://user:pass@host:5672/`；不跑 relay/消费者时可暂不启动 broker |
| `SECRET_KEY` | 生产必需 | JWT 签名密钥；不要使用示例值 |
| `ALGORITHM` | 否 | JWT 算法，默认 `HS256` |
| `PAYMENT_CALLBACK_SECRET` | 支付回调 | 桩网关的共享验签密钥 |
| `VIRTUAL_CODE_PEPPER` | 虚拟道具 | 兑换码哈希盐；不要复用 `SECRET_KEY` |
| `DEBUG` | 否 | 调试开关，默认 `false` |

以下参数使用 `config.py` 默认值，按需通过环境变量覆盖：
`ACCESS_TOKEN_EXPIRE_MINUTES`（30）、`REFRESH_TOKEN_EXPIRE_DAYS`（7）、
`ADDRESS_PEPPER`、`RISK_ADDRESS_USER_LIMIT`（3）、`RISK_ADDRESS_WINDOW_DAYS`（30）、
`DRAW_SEED_SECRET`、`REDEEM_RATE_LIMIT`（10）、`REDEEM_RATE_WINDOW_SECONDS`（60）。

> `.env` 已被 `.gitignore` 忽略；生产环境请通过密钥管理注入，不要提交真实密码。

## API 一览

所有业务接口前缀为 `/api/v1`；除特别说明外都需要
`Authorization: Bearer <access_token>`。Swagger 见 `/docs`。

### 认证与用户

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/auth/register` | 公开 | 注册，返回用户信息 |
| POST | `/auth/login` | 公开 | OAuth2 密码模式，返回 access/refresh token |
| GET | `/users/me` | 登录 | 当前用户 |
| PATCH | `/users/me` | 登录 | 修改姓名 |
| DELETE | `/users/me` | 登录 | 删除账号 |
| GET | `/users/{user_id}` | 本人或管理员 | 他人返回 404，不泄露 id 是否存在 |

### 商品

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET | `/products` | 公开 | 分页列表，支持 `category` / `status` |
| GET | `/products/{id}` | 公开 | 详情（走缓存三件套） |
| GET | `/products/{id}/odds` | 公开 | 盲盒概率公示（含 `odds_version`） |
| POST | `/products` | 管理员 | 创建商品与初始 SKU |
| PATCH | `/products/{id}` | 管理员 | 部分更新 |
| POST | `/products/{id}/skus` | 管理员 | 追加 SKU |

### 订单与支付

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/orders` | 登录 | 下单；必须带 `Idempotency-Key`（8–64 字符） |
| GET | `/orders` | 登录 | 我的订单，按创建时间倒序分页 |
| GET | `/orders/{order_no}` | 登录 | 订单详情；他人订单 404 |
| POST | `/orders/{order_no}/cancel` | 登录 | 取消 `RESERVED` 订单并归还库存 |
| POST | `/orders/{order_no}/pay` | 登录 | 发起支付；桩网关立即结算 |
| POST | `/orders/{order_no}/pay/callback` | 签名 | 网关回调，`X-Payment-Signature` 验签 |
| GET | `/orders/{order_no}/box` | 登录 | 盲盒开盒；支付前 `revealed=false` |

### 虚拟道具

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| POST | `/codes/redeem` | 登录 | 一次性核销兑换码；按用户限流 10 次/分钟 |

### 健康检查与指标

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | liveness，只探进程 |
| GET | `/health/ready` | readiness，MySQL + 迁移 |
| GET | `/health/degraded` | 软依赖体检（Redis / RabbitMQ），恒 200 |
| GET | `/metrics` | Prometheus 文本格式，不挂版本前缀 |

### 常用运维命令

```bash
cd backend

# 授予管理员（之后才能调用商品写接口）
python -m scripts.grant_admin --email admin@example.com

# 配置盲盒款式：名称:稀有度:权重:总数
python -m scripts.seed_blindbox --product <uuid> --sku <uuid> \
  --variant "常规款:COMMON:70:70" \
  --variant "稀有款:RARE:25:25" \
  --variant "隐藏款:HIDDEN:5:5"

# 导入虚拟道具码池（一行一个码）
python -m scripts.import_codes --sku <uuid> --file codes.txt --name "限定皮肤"

# 复盘某笔盲盒订单
python -m scripts.replay_draws --order <order_no>
```

## 后台任务与消息

| 组件 | 触发方式 | 作用 |
|---|---|---|
| `tasks/close_expired.py` | Celery beat，每 10s | 关闭超时未支付订单并归还库存 |
| 同上 `pay_timeout` | Celery beat，每 10s | 处理支付超时：成功则重试结算，明确失败才退回 `RESERVED` |
| `tasks/relay.py` | Celery beat，每 5s | 认领并投递 Outbox 事件，失败退避 |
| `consumers/order_paid.py` | 常驻进程 | 消费 `order.paid`，为虚拟 SKU 发码 |

事件通过 topic exchange `ecommerce.events` 投递，队列为 `q.order.paid`，
失败消息进入 `q.order.paid.dlq`。本地运行：

```bash
make worker     # Celery worker
make beat       # Celery beat
make consumer   # 消费者（前台）
make task-relay # 手工触发一轮 outbox 投递
```

## 测试

```bash
cd backend
python -m pytest -q                 # 全部
python -m pytest tests/unit -q      # 不依赖 DB 的单元测试
python -m pytest tests/integration -q
```

**当前结果（2026-12-08 实测）**：

- 共收集 **262** 个用例；
- 本地未启动 RabbitMQ：**258 passed, 4 skipped**（4 个 broker 用例自动跳过）；
- CI 中提供 MySQL/Redis/RabbitMQ service 容器：**262 个全部执行并通过**；
- 覆盖范围：并发抢购与守恒不变式、幂等重放、状态机、Redis 闸门与投影、
  Outbox/消费者、虚拟道具、限购、盲盒、RBAC、迁移一致性。

CI（[.github/workflows/ci.yml](.github/workflows/ci.yml)）依次执行：
`ruff check` → `ruff format --check` → `alembic upgrade head && alembic check`
→ `pytest -q`。

## 压测与故障演练

压测脚本在 `backend/loadtest/`，详细数据与瓶颈分析见
[docs/perf-load.md](docs/perf-load.md)。

```bash
cd backend
# 建议使用独立库与独立端口
DATABASE_URL='mysql+asyncmy://root:***@127.0.0.1:3306/ecommerce_loadtest?charset=utf8mb4'
python -m scripts.init_db && python -m alembic upgrade head
python -m uvicorn app.main:app --port 8010

python -m loadtest.prepare --base-url http://127.0.0.1:8010 \
  --stock 100 --users 200 --out loadtest/data.json
python -m loadtest.flash_sale --requests 200 --concurrency 200 \
  --config loadtest/data.json --report loadtest/flash_sale.json
python -m loadtest.mixed_read --duration 10 --concurrency 10 \
  --config loadtest/data.json --report loadtest/mixed_read.json
```

**实测（本机单进程，客户端与服务同机）**：

- 200 并发抢 100 件：成交 100、拒绝 100、超卖 0；库存
  `available/reserved/sold = 0/100/0`；吞吐约 96.6 req/s，p99 1.83s；
- 读路径（缓存命中 + 列表）10 并发：p50 29ms、p99 312ms；
- 瓶颈是数据库提交串行化，而不是连接数——详见压测报告。

故障演练使用专用容器，不影响开发依赖：

```bash
python -m scripts.chaos --scenario rabbit-down --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario redis-down  --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario restore
```

## Docker 部署

`docker-compose.yml` 编排 9 个容器：

| 服务 | 端口（仅 127.0.0.1） | 说明 |
|---|---|---|
| `mysql` | 3306 | MySQL 8，数据卷持久化 |
| `redis` | 6379 | AOF 开启，`volatile-lru` |
| `rabbitmq` | 5672 / 15672 | AMQP + 管理 UI |
| `app` | 8000 | 启动时先跑 `alembic upgrade head` |
| `celery-worker` | — | 执行定时扫描与 relay |
| `celery-beat` | — | 每 5/10 秒派发任务（只允许一份） |
| `consumer` | — | 常驻消费 `order.paid` |
| `prometheus` | 9090 | 抓取 `/metrics` 并加载告警规则 |
| `grafana` | 3000 | 预置数据源与两块面板 |

```bash
cp .env.example .env
docker compose up -d --wait
docker compose logs -f app
docker compose down          # 保留数据卷
docker compose down -v       # 连同数据卷一起清理
```

> 在部分 Windows 环境中 Docker Desktop 的端口转发依赖 `wsl.exe`，可能被安全策略
> 拦截；此时可以只把依赖跑在容器里（`make mq`），应用本机运行。CI 使用 GitHub
> Actions 的 service 容器，不受此限制。

## 可观测性

- **健康检查**：`/health`、`/health/ready`、`/health/degraded`；
  `degraded` 对 RabbitMQ 做真实 AMQP 握手（避免端口代理造成的误报）。
- **指标**：HTTP 请求量/延迟/在途数、库存操作、闸门决策、缓存命中、
  outbox 积压与投递结果、消费结果、兑换码流转、数据库连接池。
- **告警**：11 条规则，覆盖 5xx 比例、P99、在途堆积、闸门 fail-open、Outbox
  积压/失败、消费失败、连接池饱和等，见
  [rules.yml](infrastructure/prometheus/rules.yml)。
- **面板**：`infrastructure/grafana/dashboards/` 下的交易链路与事件/数据库面板。
- **日志**：JSON lines + `request_id`（响应头 `X-Request-ID` 回写，可用于串联）。

## 已知限制与后续规划

当前版本面向**演示与工程能力展示**，不是可直接收钱的生产系统：

- 支付是桩实现（`PaymentGateway`），没有真实网关、退款与对账；回调只做固定
  密钥验签，没有时间戳/nonce 防重放。
- 收货地址只保存哈希，**无法用于发货**；没有物流、售后与管理端 UI
  （商品/概率/码池通过 CLI 配置）。
- 账号体系缺 refresh 端点、令牌吊销、密码找回与邮箱验证；登录没有频率限制。
- 单实例假设：启动时全量重建投影、缺失检测协程与 Celery beat 都是单点；
  无备份/PITR、无 MySQL/Redis/RabbitMQ 高可用。
- 依赖没有 lock 文件，CI 只跑 Python 3.12；没有覆盖率门禁与类型检查。
- 本地未启动 RabbitMQ 时，4 个 broker 用例会跳过（CI 中全跑）。

如果继续推进，优先级建议：**真实支付与退款 → 地址/履约 → 账号安全
（refresh/重置/登录限流）→ 备份与多实例 → 追踪与告警路由**。

## 文档索引

| 文档 | 内容 |
|---|---|
| [PLAN.md](PLAN.md) | v4 架构决策、数据模型、状态机与任务拆解 |
| [PLAN_V5.md](PLAN_V5.md) | v5 增量计划与执行记录（Outbox、虚拟道具、限购、盲盒、压测） |
| [docs/perf.md](docs/perf.md) | 十万级数据下的索引与查询耗时 |
| [docs/perf-load.md](docs/perf-load.md) | 并发压测：守恒校验、延迟基线与瓶颈分析 |
| [docs/runbook.md](docs/runbook.md) | 告警 → 处置对照、常见故障、演练 |
| [PROJECT_AUDIT.md](PROJECT_AUDIT.md) | 对原始仓库的源码审计 |
| [PLAN_REVIEW.md](PLAN_REVIEW.md) | v4 计划评审记录 |

## License

本项目采用 [MIT License](LICENSE)，Copyright (c) 2026 AyQx1205。

你可以自由使用、修改、分发本项目的代码，包括商业用途；保留版权声明与许可声明即可。
软件按「原样」提供，不附带任何明示或暗示的担保。