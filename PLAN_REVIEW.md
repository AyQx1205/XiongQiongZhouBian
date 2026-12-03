# PLAN.md v3.1 自查报告

> **状态：已于 v3.2 修复完毕**（4 P0 + 4 P1 + 14 P2 + 4 P3 = 26 项，逐条对照见 `PLAN.md` §17.0）。
> 本报告保留作为修订依据的存档。**请勿用本文件判断当前计划的正确性** —— 文中所有"证据"指向的都是 v3.1 的行号，v3.2 已不再是那些内容。

> 审计对象：`PLAN.md`（1489 行，v3.1）
> 审计方式：全文逐节通读 + 机械一致性校验（grep 交叉引用、依赖图 vs 任务声明、枚举计数、数字自洽）
> 审计范围：**仅文档**。未修改 `PLAN.md`，未改动任何业务代码。
> 结论：**架构方向成立，但有 4 个 P0 缺陷会导致按计划执行时在阶段内卡死**。

---

## 0. 总体判断

| 维度 | 评价 | 说明 |
|---|---|---|
| 目标与范围 | **清晰** | §1 服务清单 + §16 范围外 + §15 九项决策，边界无歧义 |
| 逻辑顺序与依赖 | **有 4 处硬错位** | 跨阶段表依赖、双 owner、事件流缺口、OPS-01 无归属 |
| 步骤完整性 | **基本完整** | 27 任务覆盖 8 个改造目标，但有 2 张表只有名字没有定义 |
| 验收标准 | **大部分可执行** | 15 处验收含可跑命令；3 处验收时机或数字有误，2 处判据会误红 |
| 风险控制 | **强** | §4.8 十八行失败表、§4.3 六崩溃点表、§6.2 五崩溃点表是本文档最有价值的部分 |

需要强调的是：**P0 不等于架构错**。四条 P0 全部是「任务编排 / 表归属 / 职责归属」层面的错位，修法都是**调整任务边界或补一张表**，不需要推翻 §2–§8 的任何设计。

---

## 1. P0 —— 阻断级（按现计划执行会在阶段内卡死或产出错误结果）

### P0-1 `processed_messages` 表跨阶段缺失，T09 一执行就报错

**证据链**

| 位置 | 内容 |
|---|---|
| L288 | T09 实现的 TX② **首语句**：`INSERT IGNORE INTO processed_messages(message_id, consumer) VALUES (:mid, 'inventory.order-created')` |
| L319 | TX②b 同样以它开头 |
| L1136 | T07「原理」只写 **§4.1 四表**（inventory / stock_reservation / stock_reservation_item / outbox） |
| L225-273 | §4.1 的四张 DDL 中**没有 `processed_messages`** |
| L1236 | `processed_messages` 唯一一次建表声明在 **T17**（依赖 T16，属 P2） |

**后果**：T09 属 P1（T06–T12），T17 属 P2。P1 执行到 T09 时该表不存在，事务直接抛 `Table 'processed_messages' doesn't exist`，T09 验收 ③（多 SKU 回滚）④（200 并发）**全部无法跑**，P1 出口门无法通过。

**修改建议**（推荐方案 A）

- **A（推荐）**：把 `processed_messages` 纳入 T07 的建表范围与优先顺序，在 §4.1 补 DDL：
  ```sql
  processed_messages(
    message_id CHAR(32),
    consumer   VARCHAR(64),
    processed_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    PRIMARY KEY (message_id, consumer),
    KEY idx_processed_at (processed_at)          -- 供 30 天清理任务
  )
  ```
  T17 改为「消费基类 `shared/consumer.py` + **order 侧**建表 + 两条链的接入」，即在 T17 文件列表中把「各服务 models.py[改]」收窄为「order-service models.py[改]」。
- **B**：把 T17 整体前移到 T09 之前 —— 不可取，T17 依赖 T16（MQ 拓扑），前移会把 P1 染上 MQ 依赖，违反「P1 不含 MQ」的出口约定。

**同步改动**：§4.1 标题「四张表」→「五张表」；§12 P1 出口门加一条「`processed_messages` 存在且 `(message_id, consumer)` 唯一」。

---

### P0-2 投影重建有两个 owner，直接违反 §11 自定的「单 owner」原则

**证据链**

| 位置 | 内容 |
|---|---|
| L1146 | T08 建 `app/services/drift_sentinel.py`（inventory 进程内 5s 协程） |
| L1273 | T21 建 `inventory-service/app/tasks/reconcile_projection.py`（Celery 任务） |
| L958 | §9 拓扑：celery-worker 职责含「**投影重建** / 对账」 |
| L1040 | §11 表格：Celery Worker「投影重建与对账」 |
| L1047 | §11 兜底原则：**「同类职责只能有一个 owner，两个写者用 `SKIP LOCKED` 互抢批次会让重试策略不可推理」** |

**后果**：5s 哨兵与 Celery 重建会对同一 SKU 并发执行 `HSET inv:stock:{sku}` + `SREM inv:drift`。§5.3 的 `version` 写后校验只能发现「重建期间有新业务事务」，**发现不了「另一个重建者也在写」** —— 两个重建者会互相把对方的写入判为并发提交，陷入重做 3 次后放弃，`stock_rebuild_failed_total` 虚高，且 `inv:drift` 成员被一方 `SREM` 后另一方仍在重建。

**修改建议**

- **投影重建的唯一 owner = T08 的 `drift_sentinel`（进程内 5s 协程）**。理由：它是唯一知道「Key 被 DEL 过」的一方，且 5s 周期无法用 Celery beat 精确表达（beat 最小粒度 1s，但多副本会有并发）。
- **删除** T21 的 `reconcile_projection.py`；§9 L958 与 §11 L1040 的「投影重建」改为「对账（只读 + 告警，不重建）」。
- §4.6 补偿器第 3 条（L452「投影漂移 → DEL + 重建」）**改为「引用 §5.4，由哨兵执行」**，消除第三处描述。
- 对账（T22）保持只读 + 报差异 + 触发一次同步 `POST /internal/inventory/rebuild`（走 T08 的同一个入口，而不是自己再写一份 HSET）。

---

### P0-3 `stock.released` / `stock.confirmed` 有绑定、无消费逻辑

**证据链**

| 位置 | 内容 |
|---|---|
| L774 | `order.stock-result` ← `order.events` 绑定 **4 个 rk**：`stock.reserved` / `stock.rejected` / `stock.released` / `stock.confirmed` |
| L404 | settle 事务内写 `outbox(event_type='stock.confirmed')` —— 必然产生 |
| L359 | release 事务内写 `outbox(event_type='stock.released')` —— 补偿场景必然产生 |
| L873-887 | §8.2 联动矩阵 **只有** `stock.reserved`、`stock.rejected` 两行 |
| L1254 | T19 验收只写「① 两分支状态正确」 |

**后果**：order-service 的 `stock_result.py` 收到 `stock.confirmed`（每次支付成功都会来）与 `stock.released`（每次补偿都会来）时行为未定义。按 §6.3 的消费框架，未识别的 `event_type` 最可能抛异常 → 进 retry 链 3 次 → 进 DLQ。这会直接导致：
- T23 判据「DLQ 无新增」（L1017）失败；
- 每笔支付成功的订单都往 DLQ 塞一条消息，DLQ 变成噪音源。

**修改建议**：二选一，推荐前者。

- **A（推荐）**：在 §8.2 补两行，并在 T19 验收补两条：
  | 触发 | Order | 说明 |
  |---|---|---|
  | 收到 `stock.confirmed` | 不变 | 结算由 order 主动调用，回执仅用于对账留痕；**记录并 ack** |
  | 收到 `stock.released`（补偿） | 若为 `RESERVED` → `CANCELLED`；终态则不变 | 补偿器替 order 补了释放，order 必须同步收敛，否则订单停在 `RESERVED` 等 15 分钟超时 |
- **B**：L774 把绑定收窄为 2 个 rk。但这样 `stock.released` 的补偿语义就无法回传 order，**不推荐** —— 会让 §4.6 的 `COMPENSATION` 变成「库存释放了、订单不知道」。

---

### P0-4 OPS-01（容器不执行迁移）没有任何任务负责

**证据链**

| 位置 | 内容 |
|---|---|
| L1101 | 全文档**唯一**出现 `alembic upgrade head` 的地方，是 T02 的**手工验收命令** |
| L942 | §9 P0 只列 4 个容器，未提迁移 |
| L1093-1095 | T01 文件列表含 `docker-compose.yml` / init SQL / Dockerfile 之外无 entrypoint 改动 |
| `PROJECT_AUDIT.md` | OPS-01：compose 从不执行迁移 → 全新 `make up` 后 `users` 表不存在，所有接口 500 |

**后果**：即便 T01–T27 全部做完，`docker compose up` 冷启动后 4 个库都是空库。P0 出口门「原 31 个用例在 MySQL 上全绿」（L1055）只能靠人工先跑迁移达成，与 §12 的「可验收」定义冲突；且 §10/T26 的压测、§9 的「部署拓扑」都无法从零复现。

**修改建议**：在 T01 增加一条明确的迁移执行机制与验收。

- 机制：`shared/db.py` 暴露 `wait_for_db_and_migrate()`，各服务 Dockerfile 的 `CMD` 改为 `sh -c "alembic upgrade head && uvicorn ..."`；或用 compose 的 `command` 前置。
- 验收（写进 T01 或 T02）：
  ```bash
  docker compose down -v && docker compose up -d
  # 期望：无需任何手工命令，3 分钟内
  curl -sf localhost:8001/health/ready   # → 200
  docker compose exec mysql mysql -e "show tables from users_db" | grep users
  ```
- 并在 §9 补一句「迁移在容器启动时执行，`down -v` 后冷启动即为可用状态」。

---

## 2. P1 —— 严重（会产生不正确结果或让验收失真）

### P1-1 T20 新增 `dead_letters` 表，但没有 alembic 迁移

L1260 文件列表：`shared/consumer.py`[改]、`app/consumers/dlq.py`[新]、`app/models.py`[改]、`app/routers/internal.py`[改]。**无 `alembic/versions/*`**。
与 T13（L1206 含 `alembic/versions/0001_*.py`）、T07（L1135 含迁移）不一致。

**后果**：P3 部署后 `dead_letters` 不存在，T20 验收 ② 直接失败。

**建议**：文件列表补 `alembic/versions/0002_dead_letters.py`[新]；并在 §4.1 或 §7.5 给出该表 DDL（目前只有「记录 payload + 全量 header」一句话，字段未定）。

---

### P1-2 要求 11 的静态校验放在 T07，执行时恒成立，等于没校验

**证据**：L1141（T07 验收 ④）
```
grep -c "UPDATE inventory" == grep -c "version = version + 1"
```
T07 只建表（L1136），**T09/T10/T11 的 reserve/release/settle 语句尚未存在**。此刻两侧计数都是 0 → `0 == 0` 恒通过。等到 T09-T11 陆续写入 `UPDATE inventory`，这个校验再没人跑。

**后果**：§5.3 声称的「要求 11 的静态校验」实际从未验证过任何真实语句 —— 而这正是 §5.3 用来防「写后校验误判」的唯一自动化手段。

**建议**：
- 从 T07 移除该条（T07 保留 ①②③⑤）；
- 加入 **T12 验收 ⑥**（T10/T11 完成后）：
  ```bash
  a=$(grep -rc "UPDATE inventory" services/inventory-service/app/ | awk -F: '{s+=$2}END{print s}')
  b=$(grep -rc "version = version + 1" services/inventory-service/app/ | awk -F: '{s+=$2}END{print s}')
  [ "$a" -eq "$b" ] && [ "$a" -ge 5 ]   # ≥5 防止再次出现 0==0
  ```
- 该命令同时纳入 T27 的 CI（静态检查，不需要数据库）。

---

### P1-3 release / settle 同步 HTTP 的调用方策略是空白

**证据**
- L190（§3.4 表格）：失败后的语义 → 「调用方重试（条件更新 + 幂等返回码，§8.4）」
- L384（§4.3 崩溃点 1）：恢复 → 「调用方重试」

全文档**没有**：HTTP 超时值、重试次数、退避策略、重试耗尽后的动作。而 D3 已锁定「release 使用同步 HTTP」（L1412），这意味着这是**确定要实现**的路径，不是可选项。

**后果**：三种失败无人接手 ——
1. order 改完 `CANCELLED` 后调 release 超时（inventory 实际已提交）→ order 重试 → 200 `idempotent:true` ✓ 安全；
2. order 改完 `CANCELLED` 后进程崩溃，release 从未发出 → 只能等库存侧 `expire_at + 300s` 兜底，**订单已取消但货占着 20 分钟**；
3. `settle` 超时（inventory 已 `CONFIRMED`）→ order 不知道成功了，订单停在 `PAYING` → 90s 后 `pay_deadline` 收回 `RESERVED` → 但库存已是 `CONFIRMED`（`sold` 已加）→ **订单 `RESERVED`、库存 `CONFIRMED`，两边永久不一致**，且 §4.4 决策表会让后续 settle 返回 409 `ALREADY_RELEASED`（实际是 CONFIRMED）—— 这里还会撞上 P2-4 描述的语义问题。

**建议**：新增 §3.6「order → inventory 的同步调用契约」，明确：

| 项 | 值 |
|---|---|
| 超时 | connect 1s / read 3s |
| 重试 | 3 次，退避 1s / 2s / 4s，仅重试 5xx 与超时；**409/404 不重试** |
| 幂等依据 | `reservation_id`（服务端条件更新） |
| 耗尽后 | 写 `order_pending_actions(id, order_no, action, attempts, next_at)`，由 beat 每 30s 重放；不阻塞用户请求 |
| 场景 3 的收敛 | beat 对 `PAYING` 且 settle 已成功的订单，查 `GET /internal/reservations/{no}` 的真实状态再决定，**不靠本地推断** |

其中 `order_pending_actions` 是**新增的一张表**，需要落进 T13 的模型列表与 T21 的 beat 任务。这是唯一一处我认为**必须新增结构**的缺口。

---

### P1-4 `stock.released` 的 outbox 写入条件让事件流变成「有时有、有时无」

**证据**：L359
```sql
INSERT INTO outbox(event_type='stock.released', ...);   -- 仅非 order 发起的释放
```

**后果**：同一个业务事实（预占被释放）是否产生事件，取决于**谁发起**。下游（order）无法把 `stock.released` 当作可靠的状态源 —— 它只在补偿路径出现。而 P0-3 一旦按推荐方案 A 修好，order 就需要消费它，届时「order 自己发起的释放收不到事件」会造成 order 侧状态更新逻辑**必须同时依赖「HTTP 响应」和「MQ 事件」两条路径**，回到双写歧义。

**建议**：**去掉条件，所有 release 都写 outbox**。
- 代价：order 会收到自己发起的释放的回执，与 HTTP 200 语义重复 —— 但重复是幂等的（order 收到 `stock.released` 时若已 `CANCELLED` 则不变）。
- 收益：`stock.*` 四个事件语义统一（都是「库存侧的事实发生了」），下游只需一条规则：「以事件为准，HTTP 响应用于快速失败」。
- 若坚持保留条件，必须在 §7.1 注明「`stock.released` 的消费方仅用于补偿场景，不作为状态源」，并同步 P0-3 的修法选 B。

---

## 3. P2 —— 中（影响可执行性/可观测性，可在执行中修正）

| # | 问题 | 证据 | 后果 | 建议 |
|---|---|---|---|---|
| P2-1 | **T13「合法 10 条」计数错误，实际是 9 条** | L1208 验收 vs L847-854 状态表 | 照 10 条写测试会断言一个不存在的迁移，或漏测一条非法边 | 逐边数：CREATED→{RESERVED,REJECTED,CANCELLED}=3、RESERVED→{PAYING,CANCELLED}=2、PAYING→{PAID,RESERVED}=2、PAID→FULFILLED=1、FULFILLED→COMPLETED=1，合计 **9**。改为「合法 9 条、非法 47 条（8×7 有序对）」 |
| P2-2 | **关键路径「16 跳」实为 15 跳** | L1402 | 排期口径偏大 | 16 个节点 = 15 条边。改「15 跳」或改「16 个任务」 |
| P2-3 | **并行组 C 与 T16 依赖矛盾** | L1395「T16 可提前到 T14 之后」 vs L1229「T16 依赖 T05」 | 读者会误以为 T16 需要等 T14，实际 T05 完成即可，可提前 3 个阶段 | 改为「T16 可在 T05 完成后立即并行，不必等 T13/T14」 |
| P2-4 | **§5.2 不变式 ② 只覆盖 `available`** | L510 `Redis.available == MySQL.available`；L574 哨兵只比 available | `reserved` / `sold` 的投影错（如 release 的两次 HINCRBY 只成功一次）**哨兵与对账都发现不了** | ② 扩展为三字段相等，或明确「`reserved`/`sold` 不投影到 Redis 则从 Key 中删除」——目前 §4.5 明确要投影它们，故应扩展 ② |
| P2-5 | **中间阶段容器数无校验** | §9 给了 P1=6、P2=7，但 §12 的 P1/P2 出口门不含 `wc -l` | 中间阶段多加/少加容器无法被发现，到 P5 才发现 =12 之外 | P1/P2/P3 出口门各补一条 `= 6 / = 7 / = 9` |
| P2-6 | **覆盖率 80% 压在最后一环** | L1336 `--cov-fail-under=80`，T27 在 P5 末 | 4 个新服务从 0 到 80% 的工作量全压在交付阶段，届时只能回补测试，会阻塞 P5 出口门 | P1/P2/P3 出口门各加「本阶段新增代码覆盖率 ≥ 80%」；T27 只做汇总与门禁 |
| P2-7 | **T24 依赖漏 T02** | L1310 只写 T06/T12/T14，但 nginx 需路由 user-service | 依赖声明不完整（实际因阶段顺序不会出错，但静态检查会误判） | 补 T02 |
| P2-8 | **Celery 的 broker / result backend 未定义** | §9 L958、§11 L1040 只列职责 | 若复用 RabbitMQ，需与 §7.1 的业务 exchange 隔离（vhost 或队列前缀）；若用 Redis 作 backend，需指定 `db` 索引，否则与 `inv:*` 投影同库互相干扰（`FLUSHALL` 会连 backend 一起清） | §9 补一行：`CELERY_BROKER_URL=amqp://.../celery`（独立 vhost）、`CELERY_RESULT_BACKEND=redis://.../1`（独立 db），并声明「业务 Redis 只用 db 0，禁止 FLUSHALL 以外的跨库操作」 |
| P2-9 | **T01 结束到 T02 完成之间有「起得来但连不上库」的窗口** | L1094 T01 删 5 个 PG 实例；L1099-1101 T02 才迁 MySQL | 若按 T01 验收「4 容器」就宣告 P0 部分完成，user-service 实际 500 | T01 验收补一句「本任务结束时 user-service 预期 unhealthy（连 PG 失败），T02 后恢复」，把它写成**已知状态**而不是缺陷 |
| P2-10 | **「DLQ 重放」有两个入口** | L1040 §11 说 Celery 做「DLQ 重放」；L1260 T20 做 HTTP `internal/replay` 端点 | 与 P0-2 同源的 owner 冲突 | §11 表格删掉 Celery 的「DLQ 重放」，明确「重放只能由人工经 HTTP 端点触发，Celery 不自动重放」 |
| P2-11 | **outbox 判据「静置 60s 后必须为 0」与退避上限 60s 冲突** | L1016 判据 vs L641-642 `LEAST(1 << attempts, 60)` | 压测结束时恰好进入退避的事件，60s 后可能仍 `PENDING` → 判据误红 | 静置改 120s；或判据改为「无 `attempts >= 1` 的残留」（即「没有发生过重试」比「全部 SENT」更准确） |
| P2-12 | **T09 验收 ②「返回 `INSUFFICIENT`」措辞易误读为 HTTP** | L1161 | P1 明令「不开任何 HTTP 预占端点」（L1061），此处「返回」可能被实现成 HTTP 状态码 | 改为「`reserve()` 返回 `ReserveResult.INSUFFICIENT`（无 HTTP 层）」 |
| P2-13 | **`processed_messages` 无清理策略** | 全文档无 TTL 说明 | 该表随消息量线性增长，长期运行时成为最大表 | 在 P0-1 的 DDL 里加 `idx_processed_at`，并指定 beat 每日清理 30 天前记录 |
| P2-14 | **`dead_letters` 无表定义** | L789 只有「payload + 全量 header」 | 字段未定，T20 实现时随意发挥 | 与 P1-1 一并补 DDL |

---

## 4. P3 —— 轻（表述与一致性）

| # | 问题 | 证据 | 建议 |
|---|---|---|---|
| P3-1 | 服务端口重排（order 8003→8004）未标注为迁移项 | L40-45 vs 原仓库 compose 的 `order 8003` | T01 说明里加一句「端口按 §1 重排，原 8003 让给 inventory」 |
| P3-2 | 并行组 B 表述不准 | L1394「都依赖 T03/T05」，实际 T06 只依赖 T03 | 改「T06 依赖 T03；T07 起依赖 T03+T05」 |
| P3-3 | P0 出口门的审计关闭清单与 T04 实际范围不一致 | L1055 只列 SEC-01/02/03+BUG-01；L1112 T04 还修了 BUG-02、SEC-04 | 改为「至少包含 SEC-01/02/03、BUG-01」，并把额外项列出 |
| P3-4 | §4.6 补偿器第 3 条与 §5.4 重复描述同一动作 | L452 vs L574 | 与 P0-2 一并收敛为「引用 §5.4」 |

---

## 5. 已核对、确认无问题的部分（反向依据）

以下各项我逐条核过，**没有发现冲突**，可作为继续修订的信任基础：

1. **容器计数自洽**：§9 的 `4→6→7→9→12` 与最终拓扑 12 个服务一一对应（mysql/redis/rabbitmq/user/product/inventory/order/worker/beat/nginx/prometheus/grafana），T01 验收 `=4`、T21 `=9`、T25 `=12` 全部与 §9 表格吻合。
2. **状态机内部一致**：§8.1 的 Order 8 态与 Reservation 4 态，与 §3.3 的三种收敛场景、§3.5 的 `PAYING` 禁令、§8.2 联动矩阵、§8.3 非法迁移清单**完全对齐**，`PAYING→CANCELLED` 在四处均被排除。唯一的问题是 P2-1 的「10 条」计数。
3. **fail-open 与 ready 分级自洽**：§2.5「Redis 是软依赖」与 §5.4「Key 缺失→-1→放行」、T05 验收 ④「Redis 停→ready 200」、T08 验收 ④「重建未完成→ready 200」四处口径一致，没有残留「Redis 挂→503」。
4. **outbox 三态语义闭合**：§6.1 承诺表、§6.4 状态表、§6.2 崩溃点表、§11 职责表对 `FAILED` 的定义统一为「降频重试、唯一终态 SENT」，无「失败即放弃」的残留表述。
5. **重试链拓扑对称**：§7.1 的 2 主队列 + 6 retry + 2 DLQ，与 T16 验收的「2 主 + 6 retry + 2 DLQ」精确一致；§7.2 的四跳退避与 T20 验收 ① 一致。
6. **两个计数不混用**：`x-retry-count`（业务失败，上限 4 进 DLQ）与 `x-route-attempts`（投递失败，上限 3 进 DLQ）在 §7.5 有明确区分，T20 验收 ⑦ 覆盖后者。
7. **硬约束数字成对出现**：`pay_deadline=90s` < `reservation.grace=300s` 在 §3.5、§4.6、§15 三处一致，T21 验收 ④ 用「从配置读取后断言」而非硬编码，写法正确。
8. **`next_retry_at` 的修复是三重的**：DDL 默认值（L267）+ 禁止置 NULL 的约定（L279）+ 运行期启动自检（L745）+ 回归测试（L1140），四层都有，没有单点。

---

## 6. 建议的修订顺序

P0 四条互相独立，可一次性改完；P1 中 P1-3 会新增一张表，需要连带改 T13/T21，建议单独一批。

| 批次 | 内容 | 影响文件/章节 | 预计改动量 |
|---|---|---|---|
| **批 1** | P0-1（表归属）+ P0-4（迁移执行） | §4.1、T07、T17、T01、§12 P0 出口门 | 约 4 处，纯编排 |
| **批 2** | P0-2（owner 收敛）+ P0-3（事件补两行）+ P1-4（去掉 outbox 条件） | §4.6、§7.1、§8.2、T08、T19、T21、§9、§11 | 约 8 处，需同步 4 张表 |
| **批 3** | P1-3（新增 §3.6 调用契约 + `order_pending_actions` 表） | 新增 §3.6、T13 模型、T21 beat、§15 参数表 | 唯一一处新增结构 |
| **批 4** | P1-1/P1-2 + P2 全部 | T20、T12、§5.2、§9、§12 各出口门、T13 计数 | 逐条替换，量大但机械 |

**不建议**把 P2 留到执行期随手改：P2-1（9 条 vs 10 条）、P2-4（不变式 ② 覆盖范围）、P2-6（覆盖率前移）三条会直接决定测试代码写成什么样，事后返工成本远高于现在改文档。

---

## 7. 一句话结论

**这份计划的设计质量高于它的编排质量。** §2–§8 的一致性设计（单事务、单向闸门、outbox 三段式、状态机分离）经受住了这轮交叉校验，没有发现自相矛盾的地方；问题全部出在「27 个任务怎么切、谁拥有哪张表、哪个阶段该有什么」这一层。

四条 P0 的共同特征是：**单看每条任务都写得很细，但把任务按阶段拼起来，就有三张表和一个热点职责掉在缝里**。建议批 1、批 2 修完后，再补一次「按 P0→P5 顺序模拟执行」的桌面推演 —— 拿每条任务的文件列表去对下一阶段任务的依赖，能系统性地抓出同类的缝。
