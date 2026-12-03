# 高并发交易系统（模块化单体）

一个**限量发售**场景的电商后端：100 件库存、上千人同时抢，保证不超卖、
不少卖，并且能说清楚每一步为什么这么写。

技术栈：Python 3.12 / FastAPI / MySQL 8 / Redis / SQLAlchemy 2.0 / Alembic。

> 项目最初是 6 个微服务的骨架，后因跨服务一致性成本远高于收益，改为**单体**。
> 所有服务边界收敛到 `backend/app` 内的模块边界，用代码约定而非网络调用隔离。
> 旧实现归档在 `legacy/user-service/`，仅作参考。

## 快速开始（本机）

前置：MySQL 8（3306）、Redis（6379）。RabbitMQ 只在 T13 之后需要。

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

Linux / CI 上装了 `make` 的话，根目录有等价的 `make setup / db-init / migrate / test`。

## 目录结构

```
backend/
├── app/
│   ├── core/              # 异常、结构化日志、健康检查
│   ├── models/            # ORM：user / product / inventory / order
│   ├── schemas/           # Pydantic 请求响应
│   ├── repositories/      # 数据访问，只拼 SQL 不含业务判断
│   ├── services/          # 业务逻辑 + 事务边界
│   ├── routers/           # HTTP 层
│   └── main.py
├── alembic/versions/      # 0001 users → 0002 products → 0003 索引 → 0004 交易表
├── scripts/               # init_db / seed_products / seed_orders
└── tests/{unit,integration}
docs/perf.md               # 十万级数据下的索引与耗时证据
legacy/user-service/       # 微服务时代的实现，已搬迁
infrastructure/mysql/      # Docker 初始化 SQL（本机不用）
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
| P3 订单与异步 | T10 订单接口 ✅、T11 支付、T12 取消与关单、T13 Outbox | 进行中 |
| P4 监控与压测 | T14–T16 | 未开始 |

测试：122 passing（28 单元 + 94 集成）。核心验收 **200 并发抢 100 件，成交 100、超卖 0**。

## 已实现的机制

| 机制 | 位置 | 一句话说明 |
|---|---|---|
| 库存守恒 | `models/inventory.py` + DB CHECK | `available + reserved + sold = total`，绕过代码也改不坏 |
| 原子扣减 | `services/inventory.py` | 单条 `UPDATE ... WHERE available >= N`，无锁无窗口 |
| 只读闸门 | `scripts/gate.lua` | 零写命令，否决即终局；`FLUSHALL` 不影响正确性 |
| 投影重建 | `services/projection.py` | 写后校验 `version`，防 SET 覆盖并发 `INCRBY` |
| 空值兜底 | `scripts/project.lua` | `EXISTS` 守卫，不把缺失 Key 写成负数 |
| 幂等下单 | `services/order.py` + `Idempotency-Key` | DB 唯一键兜底，冲突返回原订单；重放 200、新建 201 |
| 状态机 | `services/order.py` | 条件更新，`PAYING→CANCELLED` 被禁止 |
| 缓存三件套 | `services/cache.py` | 空值缓存 / 互斥锁 / TTL 抖动，Redis 挂了直查 DB |
| 提交后投影 | `database.register_after_commit` | 投影只在 `COMMIT` 成功后写，回滚不影响 Redis |
| 越权保护 | `routers/orders.py` | 他人订单返回 404 而不是 403，不泄露存在性 |

## 设计文档

- `PLAN.md` —— 架构决策、数据模型、状态机、任务拆解
- `docs/perf.md` —— 索引与查询性能的实测数据
- `PROJECT_AUDIT.md` —— 对原始仓库的源码审计

## Docker

`docker-compose.yml` 仍保留（4 个容器：mysql / redis / rabbitmq / app）。
当前 Windows 环境下 Docker Desktop 的端口转发依赖 `wsl.exe`，被安全策略拦截，
宿主机端口建不起来，所以开发走本机进程。容器内通信是正常的。
