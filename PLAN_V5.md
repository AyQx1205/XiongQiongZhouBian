# PLAN_V5 — 游戏周边限量发售平台 v5 增量开发计划

> 基线日期：2026-12-07（实测：173 tests passing、`ruff check` 全绿、T14 已完成）
> 定位：`PLAN.md`（v4，高并发交易内核）的增量计划。不推翻既有设计，只补三件事：
> **收口既有缺陷 → 接通消息队列 → 长出游戏周边领域能力**。
> 本文件是待评审稿，确认后按里程碑执行，每个任务完成后在此打勾。

---

## 0. 与 PLAN.md 的关系

| 项 | PLAN.md（v4） | 本计划（v5） |
|---|---|---|
| 主线 | 限量发售的高并发正确性 | 同左，不放松 |
| 范围 | 用户 / 商品 / 库存 / 订单 | 增加：outbox、虚拟道具、限购、盲盒 |
| 架构 | 模块化单体 | 不变（明确不做微服务拆分） |
| 任务编号 | T01–T16 | 本计划用 `M<里程碑>-<序号>`，不复用 T 编号 |
| 遗留任务 | T13（outbox）、T15（压测）、T16（文档与 CI） | 分别并入 M1、M6 |

**不做**（沿用 `PLAN.md:1100`，并新增两条）：
微服务拆分、分布式事务、分库分表、真实支付网关、物流/通知渠道、ES 搜索、
用户签到/GEO、**退款体系**、**抽签/排队与定金尾款**（后者列为可选 M7/M8，做完 M6 再决策）。

---

## 1. 基线：当前已有什么、缺什么

### 1.1 已有（不需要重做）

- 交易内核：条件更新扣减、守恒 CHECK、8 态状态机、幂等键、支付两段提交、超时关单。
- Redis：只读闸门、提交后投影、version 校验、商品缓存三件套。
- 可观测：Prometheus 指标 + Grafana 12 面板 + 三级健康检查。
- 工程：173 测试、结构化日志、Alembic 迁移、compose 8 容器。

### 1.2 未收口的缺陷（M0 要修，均已实测确认）

| # | 问题 | 位置 | 影响 |
|---|---|---|---|
| 1 | 闸门在幂等重放之前，售罄后重试返回 409 | `backend/app/routers/orders.py:64` | 幂等契约在主要场景失效 |
| 2 | `REJECTED` 订单的重放返回 200 | `backend/app/services/order.py:396` | 客户端误判下单成功 |
| 3 | 密码 >72 字节直接 500 | `backend/app/schemas/user.py:17` | 中文密码 24 字即触发 |
| 4 | `0003` 的两个索引不在模型里 | `backend/app/models/product.py` | autogenerate 会删索引；测试库无索引 |
| 5 | `PENDING` 被当失败退回 `RESERVED` | `backend/app/tasks/close_expired.py:221` | 存在“钱已扣、单已关”路径 |
| 6 | 时钟混用（`NOW(3)` vs `datetime.now()`） | `close_expired.py:92` / `order.py:293` | 时区不一致时批量误关单 |
| 7 | 缓存失效在提交前 | `backend/app/services/product.py:36` | 旧值回填，脏读最长一个 TTL |
| 8 | 无 CI；依赖双源且无 lock | `.github/workflows/`（空） | 173 个测试只在本机可信 |

---

## 2. 目标与非目标

### 2.1 目标（可验收）

1. `alembic check`、CI、`make lint` 全绿，**任何 PR 不可绕过**。
2. 一条真实的 MQ 链路：`order.paid` → 消费者 → 虚拟道具发放，**broker 宕机不丢单、重复投递不重发**。
3. 三个领域能力：虚拟道具序列号池、限购、盲盒抽盒（含概率审计）。
4. 一份可复现的压测报告 + 5 分钟演示脚本 `make demo`。

### 2.2 非目标

不追求 QPS 数字、不引入 k8s、不做多机房、不做真实支付、不做前端。

---

## 3. 里程碑总览

| 里程碑 | 内容 | 人日 | 依赖 | 对应简历能力 |
|---|---|---|---|---|
| **M0** | 收口 + 门禁 | 3.5 | — | 工程质量 |
| **M1** | Outbox + RabbitMQ + 消费者 | 6.5 | M0 | **消息队列** |
| **M2** | RBAC 与管理端 | 2.5 | M0 | 安全/治理 |
| **M3** | 虚拟道具发放与核销 | 4.0 | M1 | MQ + 幂等 + 不超发 |
| **M4** | 限购与风控 | 2.5 | M0 | Redis + 条件更新 |
| **M5** | 盲盒抽盒 | 4.5 | M1、M2 | DB 建模 + 审计 |
| **M6** | 压测 / 告警 / 交付 | 4.5 | M0–M5 | 可观测 + 交付 |
| 合计 | | **28** | | |

三种交付档位（见 §15）：保底 M0+M1 ≈ 10 人日；推荐 +M3+M6 ≈ 18.5；完整 28。

---

## 4. M0 — 收口与门禁（P0，3.5 人日）

> 先把地基修平，后面所有功能都建立在幂等和状态机上。

| ID | 任务 | 改动 | 人日 |
|---|---|---|---|
| M0-1 | 幂等重放先于闸门：`create_order` 改为「先按 `Idempotency-Key` 查已存在订单 → 命中直接返回，未命中才过闸门」 | `routers/orders.py`、`services/order.py` 新增 `find_by_idem_key()` | 0.5 |
| M0-2 | `REJECTED` 重放返回 409 `OUT_OF_STOCK`，附原单号 | `routers/orders.py`、测试 2 条 | 0.2 |
| M0-3 | 密码按字节校验：schema 校验 `len(pw.encode()) <= 72`；登录侧超长直接 401 | `schemas/user.py`、`services/auth.py`、测试 3 条 | 0.3 |
| M0-4 | `Product.__table_args__` 补 `idx_products_category_status_created`、`idx_products_status_created`；新增迁移一致性测试（临时库 upgrade → check） | `models/product.py`、`tests/integration/test_migrations.py` | 0.5 |
| M0-5 | 统一时钟：写入与比较全部改为 **DB 时钟**（`NOW(3)`），`expire_at/pay_deadline` 由 SQL 生成；`payment.start` 的过期判断改用 `SELECT ... WHERE expire_at > NOW(3)` 语义 | `services/order.py`、`services/payment.py`、ADR 一段 | 1.0 |
| M0-6 | `PENDING` 保持 `PAYING`（与“网关不可达”同分支），仅 `FAILED` 回退；同步改测试 | `tasks/close_expired.py`、`test_cancel_and_timeout.py` | 0.3 |
| M0-7 | 缓存失效改 `register_after_commit`（创建/更新/加 SKU 三处） | `services/product.py`、`database.py` | 0.3 |
| M0-8 | CI：GitHub Actions（MySQL/Redis/RabbitMQ service 容器）跑 `ruff check` + `format --check` + `pytest -q` + 迁移检查；依赖单源化（pyproject 为准，生成 `requirements.lock`） | `.github/workflows/ci.yml`、`backend/pyproject.toml` | 1.0 |

**验收**

```bash
cd backend
..\\.venv\\Scripts\\python.exe -m pytest -q                      # ≥179 passed
..\\.venv\\Scripts\\python.exe -m ruff check . && ..\\.venv\\Scripts\\python.exe -m ruff format --check .
# 临时库
..\\.venv\\Scripts\\python.exe -m alembic upgrade head && ..\\.venv\\Scripts\\python.exe -m alembic check   # 无 drift
```

CI 首次全绿；幂等/密码/迁移/时钟新增回归用例覆盖上表 8 条。

---

## 5. M1 — 事件底座：Outbox + RabbitMQ（P1，6.5 人日）

> 对应原 T13。前提已确认：本机 5672/15672 可达。

### 5.1 数据模型

```sql
outbox(
  id BIGINT PK AUTO_INCREMENT,
  event_id CHAR(36) UNIQUE,          -- uuid，消费端幂等键
  event_type VARCHAR(64),            -- order.paid / order.cancelled
  event_version INT,
  aggregate_type VARCHAR(32),
  aggregate_id VARCHAR(64),
  payload JSON,
  headers JSON,                      -- trace_id 等
  status ENUM('PENDING','SENT','FAILED'),
  retry_count INT DEFAULT 0,
  next_attempt_at DATETIME(3),
  created_at DATETIME(3),
  sent_at DATETIME(3),
  last_error TEXT,
  KEY idx_outbox_ready (status, next_attempt_at)
)
processed_events(event_id CHAR(36) PK, consumer VARCHAR(64), processed_at DATETIME(3))
```

### 5.2 任务

| ID | 任务 | 产出 | 人日 |
|---|---|---|---|
| M1-1 | 迁移 `0005_create_outbox.py`（含 `processed_events`） | 迁移 + 回滚 | 0.5 |
| M1-2 | `services/outbox.py::enqueue(session, event)`：**必须在业务事务内**调用，随业务一起 commit/rollback | 模块 + 单测 | 0.5 |
| M1-3 | `tasks/relay.py`：`SELECT ... FOR UPDATE SKIP LOCKED LIMIT 100` → aio-pika `confirm_delivery` → 批量置 SENT；失败 `retry_count++` + 指数退避（1s/5s/30s），超过 5 次置 FAILED 并告警 | 模块 + Celery 任务 | 1.5 |
| M1-4 | `core/events.py`：事件信封（`event_id/type/version/occurred_at/trace_id/aggregate/payload`）+ 常量表 | 模块 + 文档 | 0.5 |
| M1-5 | `app/consumers/`：aio-pika 消费者框架，`prefetch=10`、手动 ack、异常 nack、`processed_events` 去重、失败重试 3 次后进 DLQ | 框架 + 1 个示例消费者 | 1.5 |
| M1-6 | 首个真实事件：`settle()` 事务内 `enqueue(order.paid)` | 改动 + 测试 | 0.5 |
| M1-7 | 集成测试 + 故障注入：broker 停 / 重复投递 / 消费异常 | 测试 4 类 | 1.5 |

### 5.3 验收

| 场景 | 预期 |
|---|---|
| 停 RabbitMQ 后支付 | 支付成功；`outbox_pending{status="PENDING"}` 持续增长；`relay` 报错但不影响响应 |
| 恢复 broker | 30s 内全部 SENT；消息总数 = PENDING 峰值 |
| 同一 `event_id` 投递 3 次 | 消费者只处理 1 次，`processed_events` 1 行 |
| 消费者抛异常 | 重试 3 次后进 `q.dlq`，`outbox` 不再重投，Grafana 面板可见 |
| relay 与业务并发 | 不出现同一 `event_id` 双投（SKIP LOCKED + 状态条件更新） |

---

## 6. M2 — RBAC 与管理端（P2，2.5 人日）

| ID | 任务 | 说明 | 人日 |
|---|---|---|---|
| M2-1 | `users.role`（USER/ADMIN）+ `require_admin` 依赖；启动时禁止 `DEBUG=false` 且 `SECRET_KEY` 为默认值 | 迁移 + 依赖 | 0.5 |
| M2-2 | `admin_audit_log` 表 + 写审计的依赖（操作人/动作/对象/前后值） | 迁移 + 模块 | 0.5 |
| M2-3 | 管理路由骨架：盲盒概率配置、码池导入、抽签开奖（后两者只留接口位） | `routers/admin.py` | 1.0 |
| M2-4 | 收紧既有接口：`GET /users/{id}` 改为本人或 admin；商品写接口挂 admin | 改动 + 测试 | 0.5 |

**验收**：普通用户访问管理接口 403；越权用例覆盖；审计表能还原一次改价。

---

## 7. M3 — 虚拟道具：序列号池（P2，4 人日）

| ID | 任务 | 说明 | 人日 |
|---|---|---|---|
| M3-1 | 迁移：`virtual_codes`（`code_hash` 唯一）、`virtual_deliveries` | 迁移 + 回滚 | 0.5 |
| M3-2 | 码池导入 CLI：CSV → 哈希 → 批量 `INSERT IGNORE`，输出新增/重复计数 | `scripts/import_codes.py` | 0.5 |
| M3-3 | 发放消费者：消费 `order.paid`，`UPDATE ... WHERE status='UNUSED' ORDER BY id LIMIT n`，`rowcount != n` 整体回滚；写 `virtual_deliveries` 幂等 | `consumers/issue_codes.py` | 1.0 |
| M3-4 | 核销接口：`POST /codes/redeem`，条件更新一次性核销；Redis 滑动窗口限流防爆破 | `routers/codes.py`、`core/ratelimit.py` | 1.0 |
| M3-5 | 测试：并发发码不超发、重复投递不重发、并发核销不双花、日志不含明文码 | 测试 6 条 | 1.0 |

**关键约束**

- 码只存 `code_hash`（SHA-256 + 服务端盐），明文只在导入时存在一次。
- 发码幂等锚点：`virtual_deliveries(order_no, sku_id)` 主键 + `virtual_codes.order_no` 唯一约束。
- 库存语义变更写进文档：虚拟道具的“不超发”由序列号唯一性保证，而不是计数器。

**验收**：1 万码池、200 并发订单各 1 码 → 发放 200、重复 0、剩余 9800；核销 200 次后再次核销全部 409。

---

## 8. M4 — 限购（P3，2.5 人日）

| ID | 任务 | 说明 | 人日 |
|---|---|---|---|
| M4-1 | `products.max_per_user` + `user_purchase_stats(user_id, sku_id, qty)`；下单事务内条件更新 `qty + n <= limit` | 迁移 + 条件更新 | 0.5 |
| M4-2 | Redis 前置：`scripts/limit.lua` 原子检查+计数，**提交后回写**，失败 fail-open | Lua + 服务 | 0.5 |
| M4-3 | 风控最小版：同一收货地址 ≥3 个账号下单 → `risk_flags` + 审核队列（admin 列表 + 放行/拒绝） | 迁移 + 路由 | 1.0 |
| M4-4 | 测试：同用户并发 50 次、同地址多账号、Redis 挂时 DB 仍限购 | 测试 4 条 | 0.5 |

**验收**：limit=2 时并发 50 次只成交 2 单；删除 Redis key 后仍只成交 2 单。

---

## 9. M5 — 盲盒抽盒（P4，4.5 人日）

| ID | 任务 | 说明 | 人日 |
|---|---|---|---|
| M5-1 | 迁移：`products.kind`（FIGURE/BLIND_BOX/VIRTUAL）、`box_variants`（rarity/weight/total/available）、`box_draws`（seed/odds_version） | 迁移 + 回滚 | 0.5 |
| M5-2 | 概率配置与公示：`GET /products/{id}/odds` 返回款式/概率/版本号；admin 配置概率时版本 +1 | 服务 + 路由 | 0.5 |
| M5-3 | 抽盒服务：`seed = HMAC(secret, order_no)` → 确定性抽样；命中款售罄则按权重重抽（最多 N 次，超限回退到有货款） | `services/blindbox.py` | 1.5 |
| M5-4 | 支付前隐藏结果：`OrderResponse` 在 `state != PAID` 时不返回 `variant_id`；`scripts/replay_draws.py` 复盘任意订单 | 响应裁剪 + 脚本 | 0.5 |
| M5-5 | 测试：同单多次查询结果一致、10 万次分布偏差 <1%、售罄重抽后总库存守恒、概率版本变更后可复盘 | 测试 5 条 | 1.5 |

**设计取舍（要能讲）**

- **为什么预占时就抽**：支付后才抽会“付了钱没货发”；预抽把风险前置到下单，售罄可重抽。
- **为什么结果支付后可见**：避免“抽到隐藏款但不付款”占住稀缺款。
- **为什么记 seed**：概率可复盘、可审计，是盲盒合规的底线。

---

## 10. M6 — 压测、告警与交付（P5，4.5 人日）

| ID | 任务 | 说明 | 人日 |
|---|---|---|---|
| M6-1 | Prometheus 告警规则：5xx 比例、p99>200ms、`outbox_pending>0` 持续 5m、DLQ>0、连接池饱和、闸门 fail-open 比例 | `infrastructure/prometheus/rules.yml` + 面板补 4 块 | 1.0 |
| M6-2 | k6 脚本三个场景（抢购 / 支付 / 读混合）+ 报告进 `docs/perf.md` | `loadtest/*.js` + 报告 | 1.5 |
| M6-3 | 故障演练脚本：停 Redis / 停 RabbitMQ / 造慢查询，记录表现与恢复时间 | `scripts/chaos.sh` + `docs/runbook.md` | 0.5 |
| M6-4 | `make demo` 演示脚本 + README 更新（架构图、失败模式表、限制与取舍） | 脚本 + 文档 | 1.5 |

**`make demo` 剧本（5 分钟）**

1. 起 mysql/redis/rabbitmq → 导入 100 件盲盒、50 个码。
2. 200 并发抢购 → 100 成交、0 超卖（看面板）。
3. 同 `Idempotency-Key` 重试 → 200 同单；超限购 → 409。
4. 支付 → `order.paid` 事件 → 发码 → 核销。
5. `docker stop rabbitmq` → 再支付成功 → 看积压；恢复 → 自动追平。
6. `docker stop redis` → 下单仍成功、延迟上升（fail-open 生效）。
7. 收起：Grafana 面板 + `docs/runbook.md` 的失败模式表。

---

## 11. 数据模型变更汇总

| 迁移 | 表 | 类型 |
|---|---|---|
| 0005 | `outbox`、`processed_events` | 新增 |
| 0006 | `users.role`、`admin_audit_log` | 修改 + 新增 |
| 0007 | `virtual_codes`、`virtual_deliveries` | 新增 |
| 0008 | `products.max_per_user`、`user_purchase_stats`、`risk_flags` | 修改 + 新增 |
| 0009 | `products.kind`、`box_variants`、`box_draws` | 修改 + 新增 |

规则：每个迁移必须带 `downgrade()`，并在 CI 里跑 `upgrade head → downgrade -1 → upgrade head`。

---

## 12. 事件契约

```json
{
  "event_id": "0192f3c4-...",
  "type": "order.paid",
  "version": 1,
  "occurred_at": "2026-12-10T12:00:00.123+08:00",
  "trace_id": "req-...",
  "aggregate": {"type": "order", "id": "20261210120000ab12cd34ef"},
  "payload": {"order_no": "...", "user_id": "...", "amount": "198.00",
              "items": [{"sku_id": "...", "qty": 2}], "paid_at": "..."}
}
```

| 事件 | 生产者 | 消费者 | 说明 |
|---|---|---|---|
| `order.paid` | `settle()` 事务内 | 发码、通知（日志） | 首个真实链路 |
| `order.cancelled` | `release_order()` | 埋点/未来补偿 | 可选 |
| `virtual.issued` | 发码消费者 | 通知（日志） | 可选 |

规则：事件只发**业务事实**，不发“命令”；`version` 只增不改；payload 只放消费者需要的字段，不放整张表。

---

## 13. 质量门禁与 Definition of Done

每个任务完成 = 以下全绿：

- [ ] 代码 + 迁移（含 downgrade）
- [ ] 单测（不依赖 DB）+ 集成测试（真实 MySQL/Redis/RabbitMQ）
- [ ] 失败路径测试（断 broker / 断 Redis / 重复投递 / 并发）
- [ ] 指标埋点（新链路至少 1 个 counter + 1 个 gauge）
- [ ] 文档：README 或本文件对应段落更新
- [ ] `ruff check` / `format --check` / `alembic check` / `pytest` 全绿
- [ ] CI 通过（M0-8 之后强制）

覆盖率要求：新增模块 ≥ 80%，全局不低于当前基线（不因新增代码拉低）。

---

## 14. 风险与依赖

| 风险 | 影响 | 应对 |
|---|---|---|
| RabbitMQ 只在本机可达，Docker CLI 在受限会话不可用 | M1 联调受阻 | 已确认 5672 通；CI 用 service 容器；本地起停脚本写进 runbook |
| 改时钟源导致既有 173 个测试时间断言失败 | M0 进度 | 先改测试里 `datetime.now()` 的构造方式，再改实现；一次提交只改一处 |
| 扩展状态机（若做定金尾款） | 影响 `VALID_TRANSITIONS` 与 `test_state_machine` | 状态机变更单独评审，先补测试再改实现 |
| 盲盒分布测试慢 | CI 变慢 | 10 万次抽样只在 nightly 跑，PR 用 1 万次 + 卡方检验 |
| 码池被拖库 | 安全 | 只存哈希 + 盐；核销限流；日志脱敏 |
| 范围蔓延（抽签、退款、物流） | 主线被稀释 | 冻结本计划范围，新需求进 M7 待评估 |

---

## 15. 排期建议

| 档位 | 里程碑 | 人日 | 全职（6h/天） | 业余（10h/周） |
|---|---|---|---|---|
| 保底 | M0 + M1 | 10 | 2 周 | 4 周 |
| **推荐** | + M3 + M6 | 18.5 | 3.5 周 | 7 周 |
| 完整 | + M2 + M4 + M5 | 28 | 5 周 | 10 周 |

建议：先按“推荐档”推进，M2/M4/M5 在 M1 验收后再定。每个里程碑结束打 tag（`v5.0-m1`），便于回滚与复盘。

---

## 16. 与简历的映射

| 里程碑 | 简历可写内容（示例） | 可被追问的点 |
|---|---|---|
| M1 | 事务性 Outbox + 幂等消费，broker 故障期间 0 丢单、0 重复 | 为什么不用 2PC、SKIP LOCKED 解决什么、失败重试策略 |
| M3 | 序列号池不超发、发码异步化、核销防爆破 | 唯一约束 vs 计数器的取舍、码安全 |
| M4 | DB 条件更新兜底 + Redis 前置削峰的双层限购 | Redis 挂了怎么办、为什么计数放提交后 |
| M5 | 服务端确定性随机 + 概率版本审计 | 如何证明概率没被改、为什么预抽 |
| M6 | 压测报告、告警规则、故障演练、SLO | 瓶颈在哪、如何定位、恢复了多久 |

---

## 17. 需要你拍板的决策

1. **时钟源**：统一到 DB 时钟（推荐，扫描任务已是 `NOW(3)`）还是 Python 时钟？
2. **盲盒开盒时机**：预占时抽（推荐）还是支付后抽？
3. **限购维度**：仅用户（最简单）还是用户 + 收货地址（推荐）+ 设备指纹？
4. **首期是否做 M2 管理端**：它不产生业务价值，但盲盒概率/码池导入都需要入口。
5. **抽签 / 排队 / 定金尾款**是否进 v5？建议 M6 之后再评估。

---

## 18. 变更记录

| 日期 | 变更 | 作者 |
|---|---|---|
| 2026-12-07 | 初稿 | — |
| 2026-12-07 | 确定执行方案，开始 M0 | — |

---

## 19. 执行记录

**已拍板的决策**（按「最优方案」执行，不再等待确认）：

1. 时钟源：统一到 **DB 时钟**（`services/clock.db_now`，扫描任务本来就是 `NOW(3)`）。
2. 盲盒：**预占时抽、支付后揭示**（避免“付了钱没货发”，也避免未支付占款）。
3. 限购：**用户 + 收货地址**两个维度；设备指纹留到有数据再评估。
4. M2 管理端只做 M3/M5 必需的最小入口（码池导入、概率配置），完整 RBAC 后置。
5. 抽签 / 排队 / 定金尾款 **不进 v5 首期**，M6 验收后再评估。

执行顺序：**M0 → M1 → M3 → M4 → M5 → M6**，每个大阶段结束汇报并等待指示。

### M0 — 收口与门禁（✅ 2026-12-07）

| 提交 | 内容 |
|---|---|
| `0980332` | 幂等重放先于闸门；被拒订单重放返回 409 |
| `8401a03` | 密码按 UTF-8 字节校验（注册 422 / 登录 401） |
| `63dac79` | 模型补齐两个列表索引 + 迁移一致性测试 |
| `fc18ba6` | 统一 DB 时钟，消除时区漂移 |
| `cfc1910` | `PENDING` 不再回退 `RESERVED`，仅明确失败回退 |
| `bdc9063` | 幂等重放指标跟随路由层路径 |
| `bd1cc48` | 缓存失效改到 `COMMIT` 之后 |
| `4a5b88f` | `ruff format` 全仓（为 CI 的 format 门禁铺路） |
| `af77349` | GitHub Actions；依赖清单单源化 + 一致性测试 |

**验收结果**

- `pytest -q`：**187 passed**（36 单元 + 151 集成），比 M0 前多 14 条回归用例。
- `ruff check .` / `ruff format --check .`：全绿。
- `alembic upgrade head && alembic check`：无漂移（新增测试自动跑这条链路）。
- 新增 `make check`，与 CI 门禁一致。
- CI 将在下一次 `push` 到 GitHub 后首次运行（本地无法执行 Actions）。

**遗留**

- 锁文件（`uv.lock` / `poetry.lock`）尚未生成：当前环境无法安装 `uv`/`poetry`，
  暂以「两份清单逐字一致 + 一致性测试」兜底，等能联网时补。
- `.github/workflows/.gitkeep` 因文件权限无法删除，保留无影响。

### M1 — Outbox + RabbitMQ（✅ 2026-12-08）

| 提交 | 内容 |
|---|---|
| `34e8c54` | outbox / processed_events 表、迁移 0005、aio-pika 依赖 |
| `7687406` | 事件信封（`core/events.py`）、`enqueue()`、入队指标 |
| `ad88e64` | relay：`SKIP LOCKED` + 租约 + publisher confirms + 指数退避 |
| `d3b634c` | 消费者框架 + `order.paid` 接入 + 端到端测试 |

**实现要点**

- 事件与业务同事务：`settle()` 里 `enqueue()`，回滚则事件一起消失。
- relay 用 `next_attempt_at` 当租约（60s），worker 崩溃后自动接手；
  失败 1/2/4/8s 退避，5 次后 `FAILED`。
- `publisher_confirms=True`：broker ack 之后才标 SENT，避免「写进缓冲区
  就丢」。
- 消费端手动 ack、`(consumer, event_id)` 去重、异常 `nack` 进
  `<queue>.dlq`；不在消费者内做无限重试。
- compose 新增 `consumer` 容器；Makefile 新增 `consumer` / `task-relay`。

**验收结果**

- `pytest -q`：**213 passed**（41 单元 + 172 集成），0 skipped（RabbitMQ 在线）。
- 端到端用例覆盖：支付 → outbox(PENDING) → relay → 队列 → 消费 → SENT。
- 真实 broker 用例同时验证 publisher confirms、精确路由、坏 broker 快速失败。
- `ruff` / `alembic check` 全绿（迁移一致性测试包含 0005）。

**遗留**

- 消费失败的重试目前只有「一次入 DLQ」，没有延迟重试队列（TTL + DLX）。
  等 M3 的发码消费者落地、确认重试策略需求后再加，避免为演示而过早引入
  第二套调度机制。
- relay 与消费者目前都在 compose 里单实例运行；多实例的公平性与顺序性
  不在本期范围（事件本身不要求全局顺序）。

### M3 — 虚拟道具（✅ 2026-12-08）

| 提交 | 内容 |
|---|---|
| `c7a0659` | `virtual_code_pools` / `virtual_codes` / `virtual_deliveries` + 迁移 0006 |
| `27bb9fe` | 码池导入、发码消费者、核销服务、`virtual_codes_total` 指标 |
| `96d82e5` | `POST /codes/redeem` + Redis 固定窗口限流（fail-open） |
| `e048038` | 支付 → 发码的端到端验收 |

**实现要点**

- 序列号池替代计数器：`code_hash` 唯一约束保证不超发，`virtual_deliveries`
  主键保证不重发，`FOR UPDATE` 保证不双花。
- 发码消费者由 M1 的日志消费者替换而来，**队列名与路由键未变**，生产者无感。
- 码只存 `sha256(pepper:code)`，pepper 独立于 `SECRET_KEY`。
- 核销一次生效：并发第二个请求在行锁上等待，醒来看到 `REDEEMED` → 409。
- 限流按用户 10 次/分钟；Redis 不可用时 fail-open（加固手段不变成单点故障）。

**验收结果**

- `pytest -q`：**235 passed**（42 单元 + 193 集成），0 skipped。
- 端到端：真实 RabbitMQ 上支付虚拟商品 → 自动发 2 个码 → 余码不变 →
  发放记录 qty=2。
- 核销：成功 / 重复 409 / 越权 404 / 未知 404 / 未登录 401 / 超频 429。
- 迁移：`upgrade head → check → downgrade base` 通过（0006 纳入一致性测试）。

**遗留**

- 补码后的「人工重放 DLQ」还没有脚本；M6 的 runbook 里补一条操作说明。
- 码池按 SKU 管理，暂不支持按批次/渠道分段导入（对当前规模无必要）。

### M4 — 限购与地址风控（✅ 2026-12-08）

| 提交 | 内容 |
|---|---|
| `e0c1ce0` | `products.max_per_user`、`user_purchase_stats`、`orders.address_hash` + 迁移 0007 |
| `fcbf341` | 限购强制执行、取消归还、Redis 前置/回写、地址多账号风控 |

**实现要点**

- 限购按**商品**聚合（同一手办的不同款式共享额度），与库存按 SKU 的粒度不同。
- 「先累加、再回读」而不是「先读后写」：并发下只有一个人能读到
  `qty <= limit`，另一个整单回滚；不依赖 `ON DUPLICATE KEY` 的 rowcount
  （驱动开了 `FOUND_ROWS` 会静默放过超买）。
- 取消/超时归还额度，并 `DECRBY` 缓存；`GREATEST(qty - n, 0)` 保证不为负。
- 地址只存哈希；同地址 + 同商品 30 天内 ≥3 个其他账号 → 第 4 个账号 409。
- 路由顺序变为：**幂等重放 → 限购预检 → 库存闸门 → 预占事务**。

**验收结果**

- `pytest -q`：**246 passed**（42 单元 + 204 集成），0 skipped。
- 并发用例：8 个并发请求、限购 2 → 恰好 2 个 201、6 个 409、统计=2、库存=98。
- 取消后额度恢复，可再次下单；不传地址跳过风控；地址哈希 64 位且不含明文。
- 迁移：`upgrade → check → downgrade` 通过（0007）。

**遗留**

- 风控命中后是「拒绝」而不是「进人工审核队列」：没有管理端，队列只会变成
  死数据。接 RBAC 后把 `RISK_ADDRESS_LIMIT` 的抛错换成写入审核表即可。
- 未做设备指纹/支付账号维度；需要先有数据采集。

### M5 — 盲盒（✅ 2026-12-08）

| 提交 | 内容 |
|---|---|
| `2c13f4e` | `products.kind` / `odds_version`、`box_variants`、`box_draws` + 迁移 0008 |
| `a506093` | 确定性抽盒、概率公示、支付后揭示、取消归还、复盘脚本 |

**实现要点**

- `seed = HMAC(draw_seed_secret, order_no:sku:seq)`：同一订单任何时刻复算
  结果一致；密钥不落库、结果落库，轮换密钥不影响历史。
- 首抽按**全量权重**（与公示一致），命中款售罄后从有库存款按权重顺延，
  `fallback_attempts` 记录顺延次数；`box_draws.odds_snapshot` 保存当时权重。
- 抽盒在**预占事务内**完成：支付后抽会出现「付了钱没货发」；支付前不揭示，
  避免「抽到隐藏款不付款」占住稀缺款。
- 两层库存同事务：SKU `available` 与款式 `available` 各 -1；取消/超时
  `release_draws` 各 +1 并标记 `released_at`（记录保留用于审计）。
- `seed_blindbox` 校验「款式总数之和 == SKU 库存总数」，否则拒绝执行。

**验收结果**

- `pytest -q`：**256 passed**（42 单元 + 214 集成），0 skipped。
- 用例覆盖：概率/版本公示、未支付不可见、支付后揭示且重复查询一致、
  seed 复算一致、常规款售罄后 10 单全部落在兜底款、全部售罄整单回滚
  （库存/provider 无残留）、取消后款式库存归还、两层守恒、越权 404。
- 迁移：`upgrade → check → downgrade` 通过（0008）。

**遗留**

- `replay_draws` 只能严格验证**首抽**：顺延依赖「当时各款剩余量」，没有
  逐次快照。`fallback_attempts` + 权重快照足以人工复核，但做不到全自动判定。
- 未做「整套/端盒不重复」玩法；需要按盒维护款式集合，属于玩法扩展而不是
  基础能力。

### M6 — 压测、告警与交付（✅ 2026-12-08）

| 提交 | 内容 |
|---|---|
| `43a7cf8` | 连接池指标；`rabbitmq` 探活改为真实 AMQP 握手 |
| `ad5e2de` | 11 条 Prometheus 告警规则（HTTP / 交易 / 数据库） |
| `b60c42c` | 压测脚本（抢购 / 读多）+ `docs/perf-load.md` 实测报告 |
| `4c04e23` | 故障演练脚本 + `docs/runbook.md` |
| `c455fb0` | 五分钟演示脚本 + `docs/demo.md` + Makefile 目标 |
| （本次） | Grafana「事件与数据库」面板、README / PLAN 收尾 |

**实现要点**

- 告警与处置一一对应：`rules.yml` 每条规则在 `runbook.md` 都有段落，
  没有处置办法的告警不加。
- 探活改成真实 AMQP 握手：Docker Desktop 的端口代理在容器停止后仍接受
  TCP，端口探测会误报「RabbitMQ 正常」，直到消息积压。
- 压测脚本跑完直接查库校验守恒与成交数，失败退出码非 0（可接 nightly）。
- 故障演练使用**专用容器**（RabbitMQ 5673 / Redis 6381），不碰开发依赖。

**验收结果**

- `pytest -q`：**256 passed**（42 单元 + 214 集成），0 skipped。
- 压测：200 并发抢 100 → 成交 100 / 拒绝 100 / 超卖 0，库存
  `0/100/0`；吞吐 96.6 req/s，p99 1.83s。读路径 10 并发 p50 29ms、
  p99 312ms。完整数据在 `docs/perf-load.md`。
- 演练（真实容器，已执行并恢复）：
  - RabbitMQ 停止 → `degraded` 报 `error: TimeoutError`，`ready` 仍 200，
    恢复后自动回绿；
  - Redis 停止 → 商品列表仍 200（fail-open 回源 DB），恢复后自动回绿。
- 演示脚本跑通 8 个步骤：限购 → 幂等 → 支付 → 开盒 → outbox → relay →
  发码 → 核销（首次 200 / 重复 409）。

**遗留**

- 未验证多进程/多实例（uvicorn workers、多 app 容器）下的行为；
- 压测客户端与服务同机，延迟包含客户端开销，不能当容量结论；
- Grafana 只补了事件与数据库面板，未做告警规则的可视化对照；
- `scripts/chaos.py` 若用 IDE 自带 Python 运行可能无法访问 Docker 命名
  管道，改用系统 Python（已写进 runbook §9）。

### M2 — 最小 RBAC（✅ 2026-12-08，补做）

| 提交 | 内容 |
|---|---|
| （本次） | `users.role`（USER/ADMIN）、`require_admin`、商品写接口收口、用户详情本人/管理员、`grant_admin` CLI |

**为什么现在补**：安全审计里最刺眼的一条是「商品写接口裸奔」——任何人都能
改价/下架。原计划的管理端（概率配置、码池导入 UI）仍然用 CLI，因为还没有
前端；但**管理动作必须先有权限边界**，这一步不能等。

**实现要点**

- 角色每请求从数据库读，不写进 JWT：签发后降级要立即生效。
- `GET /users/{id}` 改为本人或管理员，他人 404（403 会泄露 id 是否存在）。
- 管理员由 `scripts/grant_admin.py` 授予，没有自助升级入口。
- 管理端 UI 仍未做：概率配置/码池导入走 CLI，这是明确的遗留。

**验收**：6 条 RBAC 测试（匿名 401、普通用户 403、管理员 201、越权改/加
SKU 403、用户详情 self/admin/他人 404）；迁移 0009 通过一致性检查。

### v5 完成情况

| 里程碑 | 状态 | 提交 | 测试 |
|---|---|---|---|
| M0 收口与门禁 | ✅ | 10 | 187 |
| M1 Outbox + RabbitMQ | ✅ | 5 | 213 |
| M3 虚拟道具 | ✅ | 5 | 235 |
| M4 限购与风控 | ✅ | 3 | 246 |
| M5 盲盒 | ✅ | 3 | 256 |
| M6 压测与交付 | ✅ | 7 | 256 |
| M2 最小 RBAC（补做） | ✅ | 1 | 258 |