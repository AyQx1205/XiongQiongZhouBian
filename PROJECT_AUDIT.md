# PROJECT_AUDIT.md — E-Commerce Platform 源码审计报告

> 审计对象：`https://github.com/Zahumennov/ecommerce-platform.git` @ `d6f34c7`（main）
> 审计方式：纯静态源码审读（未运行容器、未连接数据库、未执行测试）
> 审计日期：2026-12-01
> 结论口径：**已实现** / **部分实现** / **未实现**。凡未在代码中读到实现，一律记为「未实现」，不以 README 描述为依据。

---

## 0. 一句话结论

这是一个**只有 1 个微服务被实现、其余 5 个为空目录**的骨架项目。`user-service` 的代码质量在「学习项目」层面属于中上（分层清晰、类型注解完整、有 31 个测试），但**存在 3 个可直接利用的高危安全问题、1 个阻断性启动缺陷**，且 README 中描述的 Redis / RabbitMQ / Celery / Nginx / Prometheus / Grafana / Jaeger / CI **全部未落地**。

**可上线度评估**：不可上线，当前状态为「POC / 脚手架」。核心风险不是"缺功能"，而是"看起来有的东西其实没有"——README 与代码存在系统性偏差。

| 维度 | 评分 | 说明 |
|---|---|---|
| 目录结构 | 7/10 | 分层规范，但 5 个服务是空壳 |
| 代码质量（user-service） | 7/10 | 类型注解全、docstring 缺、业务层混入 HTTPException |
| 安全 | 3/10 | 越权读用户、令牌类型不校验、弱默认密钥 |
| 可运维性 | 2/10 | 无日志、无指标、无迁移编排、浅健康检查 |
| 测试 | 5/10 | 31 个用例但只覆盖 2 层，未验证覆盖率 |
| 文档一致性 | 2/10 | README 大幅超前于代码 |

**代码规模**：应用 550 行，测试 383 行，Python 文件 23 个，API 端点 6 个，提交 15 个。

---

## 1. 目录结构与技术栈

### 1.1 实际文件树（忽略 `.git`）

```
DianShangPingTai/
├── .env.example                          # 根级环境变量模板（4 类）
├── .github/workflows/.gitkeep            # ⚠️ 空 —— 无任何 CI 配置
├── .gitignore
├── Makefile                              # 13 个 target，4 个指向空目录
├── README.md                             # 128 行，大量未实现声明
├── docker-compose.yml                    # 8 个服务（5 DB + Redis + MQ + user-service）
├── infrastructure/
│   ├── grafana/.gitkeep                  # ⚠️ 空
│   ├── nginx/.gitkeep                    # ⚠️ 空
│   └── prometheus/.gitkeep               # ⚠️ 空
├── services/
│   ├── user-service/                     # ✅ 唯一有实现的服务
│   ├── product-service/.gitkeep          # ⚠️ 空
│   ├── order-service/.gitkeep            # ⚠️ 空
│   ├── payment-service/.gitkeep          # ⚠️ 空
│   ├── delivery-service/.gitkeep         # ⚠️ 空
│   └── notification-service/.gitkeep     # ⚠️ 空
└── shared/.gitkeep                       # ⚠️ 空 —— 无跨服务共享代码
```

验证命令：`git ls-files | grep gitkeep` → 7 个占位文件，`shared/`、`infrastructure/*`、`.github/workflows/` 全部只有 `.gitkeep`。

### 1.2 声明栈 vs 实际栈

| 组件 | README 声明 | 代码事实 | 判定 |
|---|---|---|---|
| FastAPI | ✅ 每个微服务 | `app/main.py:17` 仅 user-service | **部分实现**（1/6） |
| PostgreSQL | 每服务独立库 | 5 个实例已编排，仅 `users_db` 有表 | **部分实现** |
| Redis | 缓存 + 会话存储 | 仅 `get_redis` provider，**零调用** | **未实现** |
| RabbitMQ | 服务间事件总线 | 仅容器，**无任何 AMQP 客户端依赖** | **未实现** |
| Celery | 后台任务 | 依赖、worker、task 全无 | **未实现** |
| Nginx | 反向代理 / 网关 | 空目录，compose 无此服务 | **未实现** |
| Prometheus + Grafana | 指标看板 | 空目录，compose 无，无 `/metrics` | **未实现** |
| Jaeger | 分布式追踪 | 无依赖、无 instrument、无容器 | **未实现** |
| Docker Compose | 本地编排 | ✅ 可解析，8 服务 | **已实现**（有缺陷，见 §7） |

### 1.3 实际生效的技术栈（user-service）

```
Python ^3.12 / FastAPI 0.135.x / Uvicorn 0.44.x
SQLAlchemy 2.0 (asyncio) + asyncpg 0.31 + Alembic 1.18
Pydantic v2 + pydantic-settings 2.13
python-jose[cryptography] 3.5 (JWT/HS256) + bcrypt 5.0
redis[asyncio] 7.4（已安装，未使用）
pytest 9 + pytest-asyncio 1.3 + pytest-cov 7.1 + testcontainers 4.14 + factory-boy 3.3（后两者声明但未使用）
Ruff 0.15（已配置，代码当前通不过）
```

**依赖管理**：Poetry（`package-mode = false`），非专家推荐栈的 uv，但一致。

---

## 2. 微服务清单

| 服务 | 目录 | 职责（规划） | 入口文件 | 实现状态 |
|---|---|---|---|---|
| user-service | `services/user-service/` | 注册/登录/JWT/资料 | `app/main.py:17` `app = FastAPI(...)` | **已实现**（6 端点） |
| product-service | `services/product-service/` | 商品目录、搜索 | 无 | **未实现**（仅 `.gitkeep`） |
| order-service | `services/order-service/` | 购物车、下单、历史 | 无 | **未实现** |
| payment-service | `services/payment-service/` | 支付、发票 | 无 | **未实现** |
| delivery-service | `services/delivery-service/` | 仓储、物流跟踪 | 无 | **未实现** |
| notification-service | `services/notification-service/` | 邮件、推送 | 无 | **未实现** |

### 2.1 user-service 已实现端点（全部 6 个）

| 方法 | 路径 | 函数 | 鉴权 | 文件:行 |
|---|---|---|---|---|
| POST | `/auth/register` | `register()` | ❌ 公开 | `app/routers/auth.py:16` |
| POST | `/auth/login` | `login()` | ❌ 公开 | `app/routers/auth.py:26` |
| GET | `/users/me` | `get_me()` | ✅ `CurrentUser` | `app/routers/users.py:15` |
| PATCH | `/users/me` | `update_me()` | ✅ `CurrentUser` | `app/routers/users.py:23` |
| DELETE | `/users/me` | `delete_me()` | ✅ `CurrentUser` | `app/routers/users.py:37` |
| GET | `/users/{user_id}` | `get_user()` | ❌ **无任何依赖** | `app/routers/users.py:49` |
| GET | `/health` | `health_check()` | ❌ 公开 | `app/main.py:39` |

**缺失的关键端点**：`/auth/refresh`（发了 refresh_token 却无兑换接口）、`/auth/logout`、改密码、找回密码、邮箱验证、用户列表/分页、任何 admin 接口。

### 2.2 分层实现（user-service）

```
Router  →  Service  →  Repository  →  Model
app/routers/{auth,users}.py
app/services/{auth,user}.py
app/repositories/user.py
app/models.py
```

分层到位，但**业务层反向依赖 Web 层**（见 ARCH-01），这是本项目最值得重构的架构点。

---

## 3. 数据库与数据模型

### 3.1 数据库编排

| 容器 | 库名 | 宿主端口 | 有服务使用？ |
|---|---|---|---|
| postgres-users | `users_db` | 5432 | ✅ user-service |
| postgres-products | `products_db` | 5433 | ❌ 仅起容器 |
| postgres-orders | `orders_db` | 5434 | ❌ |
| postgres-payments | `payments_db` | 5435 | ❌ |
| postgres-delivery | `delivery_db` | 5436 | ❌ |

`docker-compose.yml:5-83`。符合 Database-per-Service 模式，但 **4/5 实例纯属空转**，且全部以弱口令 `postgres/postgres` 暴露到宿主（SEC-07）。

### 3.2 数据模型：仅 1 张表

`app/models.py:11` `class User(Base)`，表 `users`：

| 字段 | 类型 | 约束 | 备注 |
|---|---|---|---|
| id | UUID | PK, `default=uuid.uuid4` | Python 端生成，DB 无 `gen_random_uuid()` |
| email | String(255) | NOT NULL, UNIQUE, index | 无大小写归一（BUG-03） |
| hashed_password | String(255) | NOT NULL | bcrypt，60 字符 |
| first_name | String(100) | NOT NULL | |
| last_name | String(100) | NOT NULL | |
| is_active | Boolean | NOT NULL, `default=True` | **仅 Python 端默认**（BUG-04） |
| is_verified | Boolean | NOT NULL, `default=False` | **永不为 true** —— 邮箱验证未实现 |
| created_at | DateTime(tz) | `server_default=now()` | |
| updated_at | DateTime(tz) | `server_default=now()`, `onupdate=now()` | `onupdate` 仅 ORM 生效（BUG-06） |

### 3.3 迁移

- 唯一迁移：`alembic/versions/6e9314e0b6ec_create_users_table.py:21` `upgrade()`，建表 + `ix_users_email` 唯一索引。
- `alembic/env.py:7` 从 `app.config.settings` 取 URL，**忽略** `alembic.ini:89` 的 `sqlalchemy.url` —— 配置项留了个误导性死值。
- **迁移从不自动执行**：`docker-compose.yml:119-140` 的 `user-service` 没有 `command`/entrypoint 跑 `alembic upgrade head`，Dockerfile 也没有。→ **OPS-01，阻断级**。
- `settings` 的 `database_url` / `secret_key` 无默认值（`app/config.py:12,18`），而 `.env` 被 gitignore。→ 新克隆执行 `make migrate-user` 会因 `ValidationError` 直接失败。

**结论**：数据模型层仅 `users` 一张表，无商品/订单/支付/物流模型，无软删除、无审计表、无 outbox 表（事件驱动必需）。

---

## 4. Redis 实际使用情况

### 4.1 结论：**未实现（仅有连接工厂，零业务调用）**

| 检查项 | 结果 | 证据 |
|---|---|---|
| 连接代码 | 有 | `app/dependencies.py:29-38` `get_redis()` |
| 依赖注入别名 | 有，**从未使用** | `app/dependencies.py:92` `RedisClient = Annotated[...]`，全项目引用数 **0** |
| 缓存策略 | **无** | 无 cache-aside / write-through / TTL 逻辑 |
| Key 设计 | **无** | 无任何 `redis.get/set/delete/expire` 调用 |
| 过期时间 | **无** | — |
| 会话/黑名单 | **无** | 无 token 黑名单，登出无法失效令牌 |
| 容器 | 有 | `docker-compose.yml:87-97`，健康检查 OK |
| 环境变量 | 有 | `REDIS_URL: redis://redis:6379`（compose:127） |

### 4.2 即便将来使用，现有写法也不对

`app/dependencies.py:30-38`：

```python
client = aioredis.Redis.from_url(settings.redis_url, ...)
try: yield client
finally: await client.aclose()
```

每个请求 **新建 client → 新建连接池 → 请求结束关闭**。Redis 连接池的复用价值被完全抵消。正确做法：`app.state.redis` 在 `lifespan` 中初始化一次，依赖只做 `yield app.state.redis`。（ARCH-04）

> README 第 11 行 "Redis — caching and session storage" 属于**未实现声明**。

---

## 5. RabbitMQ 实际使用情况

### 5.1 结论：**完全未实现（零代码）**

| 检查项 | 结果 | 证据 |
|---|---|---|
| 生产者 | **无** | 无 publish 代码 |
| 消费者 | **无** | 无 consume / callback |
| Exchange | **无** | 无声明 |
| Queue | **无** | 无声明 |
| Routing Key | **无** | 无绑定 |
| AMQP 客户端库 | **未安装** | `pyproject.toml:9-23` 无 `aio-pika` / `pika` / `aiormq` / `kombu` |
| 容器 | 有 | `docker-compose.yml:101-115`，`rabbitmq:3.13-management-alpine` |
| 依赖关系 | **无** | 没有任何服务 `depends_on: rabbitmq` |
| 管理台 | 暴露 15672 | guest/guest 默认口令（SEC-08） |

全项目检索 `rabbit|aio_pika|pika|kombu|exchange|routing_key`，`*.py` 命中数 **0**。

**判定**：RabbitMQ 只是一个"起了个容器、没人连它"的空转组件。所谓"事件驱动架构"（README:35）是 0%。

顺带：无 outbox / 无幂等键 / 无死信队列设计，将来接入时还会踩消息一致性坑。

---

## 6. Celery 任务定义与执行流程

### 6.1 结论：**完全未实现**

| 检查项 | 结果 |
|---|---|
| `celery` 依赖 | **无**（`pyproject.toml` 全文无 celery） |
| `Celery(...)` app 实例 | **无** |
| `@app.task` / `@shared_task` | **无** |
| worker / beat 容器 | **无**（compose 8 个服务里没有） |
| broker 配置 | **无** |
| 结果后端 | **无** |
| 定时任务 | **无** |

全项目检索 `celery`，`*.py` 命中数 **0**，仅 README:13 出现一次文字声明。

**判定**：不存在任何任务定义与执行流程，连骨架都没有。README 的 "Celery — background task processing" 为**未实现声明**。

---

## 7. Docker Compose 配置与依赖关系

`docker compose config --services` 实测输出 8 个服务：`redis, postgres-users, user-service, postgres-delivery, postgres-orders, postgres-payments, postgres-products, rabbitmq`。配置文件可正常解析。

### 7.1 服务清单与依赖

| 服务 | 镜像/构建 | 端口 | healthcheck | depends_on |
|---|---|---|---|---|
| postgres-users | postgres:16-alpine | 5432 | ✅ pg_isready | — |
| postgres-products | postgres:16-alpine | 5433 | ✅ | — |
| postgres-orders | postgres:16-alpine | 5434 | ✅ | — |
| postgres-payments | postgres:16-alpine | 5435 | ✅ | — |
| postgres-delivery | postgres:16-alpine | 5436 | ✅ | — |
| redis | redis:7-alpine | 6379 | ✅ redis-cli ping | — |
| rabbitmq | rabbitmq:3.13-management-alpine | 5672/15672 | ✅ diagnostics ping | — |
| user-service | `./services/user-service` | 8001 | ✅ curl /health | postgres-users(healthy), redis(healthy) |

### 7.2 编排缺陷

| 编号 | 问题 | 位置 | 影响 |
|---|---|---|---|
| OPS-01 | **不跑数据库迁移** | compose:119-140 | 全新 `make up` 后 `users` 表不存在，所有接口 500。README Quick Start 直接踩坑 |
| OPS-03 | 无 `restart` 策略 | 全部服务 | 崩溃不自动恢复 |
| OPS-04 | 无资源限制 / 无自定义网络 | — | 无隔离、无上限 |
| OPS-05 | 4 个 PG + RabbitMQ 常年空转 | compose:21-83,101 | 内存浪费，端口冲突（5432 常与本地 PG 冲突） |
| OPS-06 | healthcheck `pg_isready -U postgres` 硬编码用户 | compose:16 等 | 改 `POSTGRES_USER` 后健康检查恒失败 |
| SEC-07 | 5 个 DB 全部发布到宿主 + 弱口令 | compose:11-12 等 | 本机任意进程可连库 |
| SEC-08 | RabbitMQ 管理台 guest/guest 暴露 15672 | compose:104-108 | 默认可接管消息总线 |
| CFG-01 | `SECRET_KEY` 默认 `local-dev-secret-key` | compose:128 | 未覆盖即弱密钥可伪造 JWT（SEC-03） |
| CFG-02 | `DEBUG: "true"` 硬编码 | compose:129 | 生产若沿用则 SQL 全量回显（含明文数据） |
| CFG-03 | 缺 `ALGORITHM` / `ACCESS_TOKEN_EXPIRE_MINUTES` 等传递 | compose:125-129 | 与根 `.env.example` 不一致，配置漂移 |

### 7.3 缺失的编排服务

README 声称可访问的服务在 compose 中**均不存在**：`nginx`（无）、`prometheus`（无）、`grafana`（无，README:48 却说 localhost:3000）、`jaeger`（无，README:49 说 16686）、`celery-worker`（无）、`celery-beat`（无）、`product/order/payment/delivery/notification-service`（无）。

---

## 8. 异常处理、日志、测试、配置管理

### 8.1 异常处理 —— **部分实现（薄弱）**

| 现状 | 位置 | 问题 |
|---|---|---|
| 仅用 `HTTPException` 抛业务错误 | `app/services/user.py:17,27,32,37,46` | 业务层耦合 `fastapi`（ARCH-01） |
| 无全局 `exception_handler` | `app/main.py` 全文 | 未捕获异常直接 500 + 堆栈泄露风险 |
| 无统一错误响应体 | — | FastAPI 默认 `{"detail": ...}`，与 `MessageResponse` 风格不一 |
| 无领域异常体系 | — | 无法区分"用户不存在"与"DB 挂了" |
| 无 `IntegrityError` 处理 | `app/repositories/user.py:14-24` | 唯一键冲突 → 500（BUG-01） |
| `uuid.UUID(user_id)` 未捕获 `ValueError` | `app/dependencies.py:68` | 畸形 sub → 500（BUG-02） |
| 无重试/熔断 | — | 跨服务调用（未来）无保护 |

### 8.2 日志 —— **基本未实现**

- **应用代码内 `logging` 命中 0 处**（`grep -rn "getLogger\|logging\." services/user-service/app` 无结果）。
- 唯一 logging 配置在 `alembic.ini:115-140`，只服务迁移命令。
- 无结构化日志（JSON）、无 request_id、无关联 ID、无访问日志中间件。
- `settings.debug` 唯一作用是 `database.py:11` 的 `echo=True`（回显 SQL），**未传给 `FastAPI(debug=...)`**（`main.py:17-24`），语义误导。
- 无敏感字段脱敏（SQL echo 会打 `hashed_password`）。

### 8.3 测试 —— **部分实现（31 用例，覆盖 2 层）**

| 层 | 文件 | 用例数 | 说明 |
|---|---|---|---|
| 单元 | `tests/unit/test_auth_service.py` | 13 | 密码哈希 7 + access token 4 + refresh token 2 |
| 集成 | `tests/integration/test_auth_endpoints.py` | 18 | 注册 6 / 登录 3 / me 3 / patch 2 / delete 2 / get_user 2 |
| 合计 | — | **31** | |

**未覆盖**：`UserRepository`、`UserService`（除 auth 工具）、`get_current_user`/`get_current_active_user` 依赖、`config`、`models`、`main`（健康检查）。`/users/{user_id}` 的**鉴权缺失**恰好因为测试也传了 token（`test_auth_endpoints.py:208-211`）而被掩盖 —— 测试没有"无 token 访问该端点应 401"的反向用例。

测试基础设施问题：

| 编号 | 问题 | 位置 |
|---|---|---|
| TST-01 | `get_redis` 未被 override，一旦有用端点即连真实 localhost:6379 | `tests/conftest.py:50-61` 只覆盖 `get_db` |
| TST-02 | pytest-asyncio 1.3 + session 级 async fixture，未配置 `asyncio_default_fixture_loop_scope` | `pyproject.toml:43-45`（**未运行验证，存在事件循环作用域冲突风险**） |
| TST-03 | `factory-boy`、`testcontainers` 已装，仅有 testcontainers 被 conftest 使用；**无任何 factory 定义** | `grep -rn factory` → 0 业务命中 |
| TST-04 | 无 `markers` 定义区分 unit/integration，靠目录区分 | `pyproject.toml` |
| TST-05 | 无 E2E 测试（README:91 声称有三层） | — |
| TST-06 | 覆盖率门禁只在 Makefile `test-cov` 存在，**无 CI 执行**，`--cov-fail-under=80` 形同建议 | `Makefile:57-58` |

> 提交 8fa5090 声称 "81% test coverage"，**本次审计未执行测试，无法验证**。

### 8.4 配置管理 —— **部分实现**

| 现状 | 位置 | 评价 |
|---|---|---|
| Pydantic Settings + `env_file=".env"` | `app/config.py:23-27` | ✅ 规范 |
| `lru_cache` 单例 | `app/config.py:30-32` | ✅ 但 `settings` 又在模块级实例化（`:35`），缓存意义打折 |
| 必需项无默认（`database_url`, `secret_key`） | `app/config.py:12,18` | ✅ 强制注入，但无友好错误提示 |
| **无默认密钥强校验** | 全局 | ❌ 弱密钥可静默启动（SEC-03） |
| 两份 `.env.example` 内容不一致 | `.env.example` vs `services/user-service/.env.example` | ❌ 根级缺 `APP_NAME`/`REFRESH_TOKEN_EXPIRE_DAYS`，服务级缺 MQ 变量 |
| 无分环境配置（dev/staging/prod） | — | ❌ |
| 无密钥管理（Vault/KMS/Secrets Manager） | — | ❌ 明文 env |

---

## 9. README 声明 vs 代码实现（差距矩阵）

| # | README 声明 | 代码事实 | 判定 |
|---|---|---|---|
| 1 | 6 个微服务（`:19-28`） | 1 个有实现，5 个 `.gitkeep` | **未实现 5/6** |
| 2 | Redis 缓存 + 会话存储（`:11`） | `get_redis` 零调用 | **未实现** |
| 3 | RabbitMQ 事件总线（`:12,35`） | 无 AMQP 客户端库 | **未实现** |
| 4 | Celery 后台任务（`:13`） | 无依赖无代码 | **未实现** |
| 5 | Nginx 反代/网关（`:14`） | `infrastructure/nginx/.gitkeep` | **未实现** |
| 6 | Prometheus + Grafana（`:16`） | 空目录 + 无 `/metrics` + 无容器 | **未实现** |
| 7 | Grafana localhost:3000（`:48`） | **无此容器**，访问必然失败 | **未实现** |
| 8 | Jaeger UI localhost:16686（`:49`） | 无依赖无容器 | **未实现** |
| 9 | 服务间 REST 同步调用（`:34`） | 无任何 `httpx` 客户端调用代码（`httpx` 仅测试用） | **未实现** |
| 10 | 每服务独立可部署（`:36`） | 仅 1 个有 Dockerfile | **部分实现 1/6** |
| 11 | `shared/` 跨服务公共代码（`:61`） | 仅 `.gitkeep` | **未实现** |
| 12 | CI/CD pipelines（`:63-64`） | `.github/workflows/` 仅 `.gitkeep` | **未实现** |
| 13 | 覆盖率 <80% CI 失败（`:103-104`） | 无 CI 文件 | **未实现** |
| 14 | 三层测试金字塔（`:87-91`） | 2 层（unit + integration），无 E2E | **部分实现** |
| 15 | `make test-unit/test-integration/test-cov`（`:110-116`） | Makefile 有，目标存在 | **已实现** |
| 16 | `make dev-product` / `dev-order`（`:75-83,30-33`） | 目录为空，命令必失败 | **未实现** |
| 17 | `make up` 一键可用（`:41-42`） | 不跑迁移 → 表缺失 → 500 | **部分实现（不可用）** |
| 18 | Database per Service（`:33`） | ✅ 5 实例 + `users_db` | **已实现** |
| 19 | Conventional Commits（`:119-128`） | 15 条提交基本符合 | **已实现** |
| 20 | factory-boy 测试工厂（`:98`） | 已装未用 | **未实现** |
| 21 | 邮箱验证 | `is_verified` 字段存在但永不为 true | **未实现** |
| 22 | refresh token 流程 | 签发但无 `/auth/refresh` | **部分实现** |

**可信声明仅 4 条**（18、19、15、部分 17）。README 与代码的偏差是本项目**最大的工程风险**——它会让新成员按文档排期，实际全部从零开始。

---

## 10. 问题清单

分级：**P0 阻断**（安全可直接利用 / 功能不可用）、**P1 严重**、**P2 一般**、**P3 优化**。

### 10.1 P0 — 必须立即修

| ID | 类型 | 问题 | 位置 | 说明 |
|---|---|---|---|---|
| SEC-01 | 越权/信息泄露 | `GET /users/{user_id}` **完全无鉴权**，任何匿名者持有 UUID 即可读取他人邮箱、姓名、注册时间 | `app/routers/users.py:45-51` | 对比 `/users/me` 有 `CurrentUser`，此处签名只有 `(user_id, service)`。UUID 虽难猜，但会在订单/评论等处泄露，且属"设计级越权" |
| SEC-02 | 认证绕过 | `get_current_user` **不校验 JWT 的 `type` 声明**，refresh token 可直接当 access token 用 | `app/dependencies.py:56-71`（`payload.get("sub")` 后未判断 `payload.get("type") == "access"`） | 30 分钟访问令牌的有效期被 7 天刷新令牌绕过（`config.py:21`）。且无黑名单无法撤销 |
| SEC-03 | 密钥管理 | `SECRET_KEY` 默认 `local-dev-secret-key`，无启动期弱密钥校验 | `docker-compose.yml:128`、`.env.example:13`、`services/user-service/.env.example:12` | 未覆盖默认值 → 可离线伪造任意 `sub` 的合法 JWT，直接接管任意账号。配合 SEC-02 可在 7 天内持续访问 |
| BUG-01 | 竞态 | 注册先 `exists_by_email` 再 `create`，非原子 → 并发下 `IntegrityError` 冒泡为 **500** 而非 409 | `app/services/user.py:16-22` + `app/repositories/user.py:14-24` | 应先尝试插入并捕获 `IntegrityError` 转 409 |
| OPS-01 | 阻断 | Compose 不执行 Alembic 迁移，全新环境 `users` 表不存在 | `docker-compose.yml:119-140` | `make up` 后所有 `/auth/*`、`/users/*` 全 500。README 的 Quick Start 是坏的 |

### 10.2 P1 — 严重

| ID | 类型 | 问题 | 位置 |
|---|---|---|---|
| SEC-04 | 配置错误 | CORS `allow_origins=["*"]` + `allow_credentials=True`，规范不允许组合；一旦收窄不了就等于任意站点可携带凭证调用 | `app/main.py:26-32` |
| SEC-05 | 用户枚举 | 登录时未知邮箱**提前 return，不执行 bcrypt 校验** → 响应时间差可枚举注册用户；且无速率限制/锁定 | `app/services/user.py:25-30`、`app/routers/auth.py:26-33` |
| SEC-06 | 密码策略 | 仅校验"含大写 + 含数字"，无小写/特殊字符/泄露库检查；密码上限 64 **字符**，非 ASCII 可超 bcrypt 72 字节被静默截断 | `app/schemas.py:18-27` |
| BUG-02 | 未捕获异常 | `uuid.UUID(user_id)` 对非 UUID 的 `sub` 抛 `ValueError` → 500 而非 401 | `app/dependencies.py:62-68` |
| BUG-03 | 数据一致性 | 邮箱未归一化（无 `lower()`），`A@x.com` 与 `a@x.com` 可注册为两个账号；登录区分大小写 | `app/repositories/user.py:32-36`、`app/schemas.py:9-12` |
| BUG-04 | Schema 缺陷 | `is_active` / `is_verified` 仅有 Python 端 `default`，迁移中无 `server_default` → 任何非 ORM 写入（SQL 脚本、数据导入、他服务）触发 NOT NULL 违约 | `app/models.py:37-46` vs `alembic/versions/6e9314e0b6ec_...py:30-31` |
| BUG-05 | 事务时机 | 提交发生在 `get_db` 的 teardown（FastAPI ≥0.106 在**响应发送之后**执行）→ commit 失败时客户端已收到 2xx，数据实际回滚，且写请求（含 GET）都会发一次 COMMIT | `app/dependencies.py:19-26` |
| ARCH-01 | 分层倒置 | 业务层 `UserService` 直接 `raise HTTPException`，领域逻辑绑定 Web 框架，无法被 Celery/CLI/消息消费者复用 | `app/services/user.py:3,17,27,32,37,46` |
| ARCH-02 | 重复实现 | `get_db` 有两份，签名已漂移（`AsyncGenerator` vs `AsyncSession`）；实际生效的是 `dependencies.py` 版本，`database.py:29-36` 为**死代码** | `app/database.py:29` / `app/dependencies.py:19` |
| LINT-01 | 质量门禁 | `auth.py:5` 导入 `LoginRequest` 从未使用 → Ruff `F401`（`pyproject.toml:55` 已启用 `F`），即 `ruff check` **当前不通过**；且无 lint target / 无 CI | `app/routers/auth.py:5` |
| ARCH-03 | 可观测性 | 无全局异常处理器、无 request-id、无统一错误体、无审计日志 | `app/main.py` |
| OPS-02 | 日志 | 应用零日志代码，唯一 logging 配置在 `alembic.ini` | 全局 |

### 10.3 P2 — 一般

| ID | 问题 | 位置 |
|---|---|---|
| BUG-06 | `updated_at` 的 `onupdate=func.now()` 是 ORM 级，原生 SQL 更新不会刷新时间戳 | `app/models.py:52-57` |
| BUG-07 | 健康检查不探测依赖，DB/Redis 宕机仍返回 `ok` → compose healthcheck 形同虚设 | `app/main.py:38-40` |
| ARCH-04 | Redis 客户端每请求新建并关闭，无连接复用；应由 lifespan 管理单例 | `app/dependencies.py:29-38` |
| ARCH-05 | `lifespan` 为空，无 `engine.dispose()`，`--reload` 下连接池泄漏 | `app/main.py:10-14` |
| ARCH-06 | 无 API 版本前缀（`/auth`、`/users` 直挂根），breaking change 无法平滑过渡 | `app/routers/*.py:8` |
| ARCH-07 | 死代码：`LoginRequest`（schema 定义+导入均未用）、`DBSession`/`RedisClient`/`UserRepo` 别名未使用 | `app/schemas.py:35`、`app/dependencies.py:91-93` |
| ARCH-08 | 无服务间鉴权机制（内部调用凭证 / mTLS / 服务令牌） | — |
| OPS-07 | 无 `.dockerignore`，`COPY . .` 会把 `tests/`、`alembic/`、本地 `.env` 打入镜像层 | `Dockerfile:23` |
| OPS-08 | Dockerfile 用 `curl ... | python3` 安装 Poetry，未固定版本（供应链风险）；`DEBUG=true` 时镜像内含 dev 工具链 | `Dockerfile:12-13` |
| OPS-09 | 分支模型名存实亡：`origin/develop` 与 `origin/main` 同 SHA；`feature/user-service` 已合并未删 | git refs |
| DOC-01 | Makefile 4 个 target 指向空目录，执行必然失败 | `Makefile:29-30,40-44` |
| DOC-02 | Makefile 注释为乌克兰语，团队协作障碍 | `Makefile:20` |
| CFG-04 | `alembic.ini:89` 的 `sqlalchemy.url` 是死值，`env.py` 实际用 `settings` → 误导 | `alembic.ini:89` |
| CFG-05 | 根 `.env.example` 与服务级 `.env.example` 字段不一致 | 两份文件 |
| TST-01 | `get_redis` 未在测试中 override，未来用 Redis 的端点会连真实实例 | `tests/conftest.py:50-61` |
| TST-02 | pytest-asyncio 1.3 + session 级 async fixture 缺 `asyncio_default_fixture_loop_scope`，存在事件循环冲突风险（未运行验证） | `pyproject.toml:43-45` |
| TST-03 | 无 repository / service / dependency 层测试；`/users/{user_id}` 缺"无 token 应 401"的反向用例，掩盖了 SEC-01 | `tests/` |

### 10.4 P3 — 优化

- 无 `mypy`/`pyright` 类型检查，无 `pre-commit`。
- `httpx` 被列为主依赖但仅测试使用（`pyproject.toml:18`）。
- `UserResponse` 直接暴露 `is_verified`，但该字段永不变更，语义误导。
- `PATCH /users/me` 允许空 body `{}`，返回 200 无变更，宜 400。
- 无分页/限流/请求大小限制。
- 无 `Content-Security-Policy`/安全响应头中间件，`/docs`、`/redoc` 在生产仍开放（`main.py:22-23`）。
- 无数据库连接超时/语句超时配置（`database.py:9-15`）。
- 无 `ids` 索引策略评审：仅 email 有索引，未来按 `created_at` 排序需补。
- `settings` 模块级实例化 + `lru_cache` 双重单例，测试难以替换。

---

## 11. 改造建议

### 阶段 0：止血（1 天内，P0）

1. **修 SEC-01**：`users.py:45` 的 `get_user` 加 `current_user: CurrentUser`；若确需公开资料，则改为独立的 `PublicUserResponse`（不含 email），并补反向测试。
2. **修 SEC-02**：`dependencies.py:56-71` 增加：
   ```python
   if payload.get("type") != "access":
       raise credentials_exception
   ```
   同时给 `jwt.decode` 加 `options={"require": ["exp", "sub"]}`。
3. **修 SEC-03**：`config.py` 用 `field_validator` 拒绝 `secret_key in {"change-this-secret-in-production", "local-dev-secret-key"}` 且长度 < 32；compose 去掉默认值改为 `${SECRET_KEY:?SECRET_KEY is required}`。
4. **修 BUG-01**：`UserService.register` 改为「直接插入 + 捕获 `IntegrityError` → 409」，删除 pre-check。
5. **修 OPS-01**：加 `services/user-service/entrypoint.sh`（`alembic upgrade head && exec uvicorn ...`）或 compose `command`；并在 `depends_on` 保留 healthy 条件。

### 阶段 1：架构归位（2–3 天，P1）

6. **引入领域异常层**：`app/exceptions.py` 定义 `DomainError / NotFoundError / ConflictError / AuthError`；`services/*` 只抛领域异常；`main.py` 注册 `app.exception_handler` 映射为 HTTP。→ 解 ARCH-01，为 Celery/RabbitMQ 复用铺路。
7. **合并重复 `get_db`**：删除 `database.py:29-36`，统一由 `dependencies.py` 提供；顺带把 commit 从 teardown 移到 service 层显式提交（解 BUG-05）。
8. **统一错误响应体** + `request_id` 中间件 + 结构化日志（`structlog` 或 `logging` + JSON formatter）。
9. **修 CORS**：改为白名单 + `allow_credentials` 二者取一（解 SEC-04）。
10. **登录加固**：对未知邮箱执行一次 dummy `bcrypt.checkpw`（恒定时间）；加 `slowapi` 限流（解 SEC-05）。
11. **邮箱归一化**：`schemas.py` 用 `field_validator` 统一 `lower()`；DB 建 `lower(email)` 唯一索引（解 BUG-03）。
12. **修 BUG-02/BUG-04/BUG-06/LINT-01**：`uuid.UUID` 包 `try/except ValueError`；迁移补 `server_default`；`updated_at` 改 DB 触发器或显式赋值；删未用导入。

### 阶段 2：补齐真实能力（1–2 周）

13. **Redis 落地**：`lifespan` 建单例连接池；实现 ①refresh token 白名单/黑名单（解决无法登出）②`user:{id}` 资料缓存（TTL 300s，写后失效）③登录失败计数限流。给出 Key 规范：`{service}:{entity}:{id}:{version}`。
14. **认证补全**：`POST /auth/refresh`（校验 `type=="refresh"` + 旋转 refresh token）、`POST /auth/logout`（黑名单）、改密码、`is_verified` 落地（邮件令牌 + `POST /auth/verify`）。
15. **引入 `aio-pika` + outbox**：`shared/events/` 定义事件 schema（`UserRegistered`、`UserDeleted`），Exchange `user.events`（topic），Routing Key `user.registered` / `user.deleted`，Queue `notification.user-events`，DLX `user.events.dlq`。同库事务内写 outbox 表，独立 publisher 投递 —— 避免"发消息成功但事务回滚"。
16. **引入 Celery**：`services/notification-service/` 起 worker + beat，broker 复用 RabbitMQ，任务如 `send_welcome_email` / `send_verification_email`。
17. **补 5 个服务骨架**：复制 `user-service` 分层，先把 `/health` + 1 个 CRUD 打通，再补业务。

### 阶段 3：可运维化（1 周）

18. **Nginx 网关**：`infrastructure/nginx/nginx.conf`，路由 `/api/users/* → user-service:8001` 等，统一 `/api/v1` 前缀（解 ARCH-06）。
19. **可观测性**：接入 `prometheus-fastapi-instrumentator` 暴露 `/metrics`；`opentelemetry-instrumentation-fastapi` + Jaeger；compose 补 prometheus/grafana/jaeger 三件套；`infrastructure/prometheus/prometheus.yml` 抓取配置。
20. **CI/CD**：`.github/workflows/ci.yml` —— ruff check + ruff format --check + pytest --cov-fail-under=80 + `docker compose build`；`.github/workflows/cd.yml` 推镜像。
21. **健康检查分级**：`/health/live`（进程存活）+ `/health/ready`（DB + Redis + MQ 探活）。
22. **镜像瘦身**：加 `.dockerignore`（`tests/`、`.git/`、`.venv/`、`*.md`、`.env*`），Poetry 固定版本，多阶段构建。

### 阶段 4：工程规范（持续）

23. 引入 `mypy --strict`（或 `pyright`）+ `pre-commit`。
24. Makefile 补 `lint` / `fmt` / `typecheck`；删除指向空目录的 target 或改为报错提示；注释统一英文。
25. **重写 README**：加"实现状态"表格（✅/🚧/⬜），把未实现项显式标注为 Roadmap，避免文档超前。
26. 分支策略：`develop` 领先 `main`，删除已合并 feature 分支，启用 PR 模板与 CODEOWNERS。

---

## 12. 附：本次审计的可复现验证方式

```bash
# 服务清单（不启动容器）
docker compose config --services

# 空壳服务确认
git ls-files | grep gitkeep

# Redis / RabbitMQ / Celery 零实现确认
grep -rn "RedisClient" services/user-service/app          # 仅定义，0 引用
grep -rniE "aio_pika|pika|kombu|celery|exchange|routing_key" --include='*.py' .   # 0 命中

# 应用日志零实现确认
grep -rn "getLogger\|logging\." --include='*.py' services/user-service/app        # 0 命中

# 未使用导入（Ruff 会报 F401）
grep -n "LoginRequest" services/user-service/app/routers/auth.py

# 端点鉴权核对
grep -n -A4 "@router.get" services/user-service/app/routers/users.py

# 规模统计
for f in $(find services/user-service/app -name '*.py'); do wc -l "$f"; done | awk '{s+=$1} END {print s}'   # 550
```

> 注：本次审计**未执行** `docker compose up`、`pytest`、`alembic upgrade`，因此"81% 覆盖率"、"测试是否通过"、"容器能否起"三项结论标注为「未验证」，不做推测。

---

## 13. 结语

项目骨架是对的：Database-per-Service、分层清晰、类型齐全、Alembic 与 testcontainers 都选了正确工具。问题在于**"骨架被当成了建筑"**——README 描述的是一个具备事件驱动与全链路可观测性的系统，代码里只有 550 行的一个用户服务，且这个服务自带 3 个可被直接利用的安全洞。

建议的处置顺序不是"补功能"，而是：**先关洞 → 再把分层归位 → 再让声明与实现对齐**。否则在 SEC-01/SEC-02 未修的情况下继续叠加服务，越权面会以服务数量乘数级放大。

（报告结束）
