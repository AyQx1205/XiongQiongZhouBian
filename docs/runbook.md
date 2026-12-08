# Runbook（v5）

> 只写「出问题时要做什么」。设计理由在 `PLAN.md` / `PLAN_V5.md`，
> 压测数据在 `docs/perf-load.md`。

## 1. 先看哪里

| 入口 | 用途 |
|---|---|
| `GET /health` | 进程活着吗（不探依赖） |
| `GET /health/ready` | MySQL + 迁移是否就绪；**Redis/MQ 挂了这里必须仍是 200** |
| `GET /health/degraded` | Redis / RabbitMQ 是否可用（恒 200，看 `checks`） |
| `GET /metrics` | 所有指标；Prometheus 抓这里 |
| 日志 | JSON lines，按 `request_id` 串一次请求；错误响应里带同一个 id |

**一条经验**：`ready` 变红 = 别接流量；`degraded` 变红 = 接流量但降级运行。
前者是事故，后者是告警。

## 2. 告警 → 处置对照

| 告警 | 先查 | 处置 |
|---|---|---|
| `HighErrorRate` | `/metrics` 的 `http_requests_total{status=~"5.."}` 按 path 拆 | 定位路由 → 日志 `request_id` → 若是 DB 连接类错误，转 §4 |
| `HighLatencyP99` | `db_pool_checked_out`、`outbox_pending` | 池满转 §4；outbox 积压转 §3；都正常则看慢查询日志 |
| `RequestsStuckInFlight` | `db_pool_*`、`/health/degraded` | 同上；若 Redis 超时导致请求堆积，转 §5 |
| `StockGateFailOpenSpike` | `stock_gate_decisions_total{decision="fail_open"}`、Redis 健康 | 投影缺失 → 重建：`python -m app.scripts.rebuild --missing`；Redis 故障 → §5 |
| `OutboxBacklog` | `outbox_published_total{result}`、RabbitMQ 健康、celery worker/beat | 转 §3 |
| `OutboxFailedMessages` | `SELECT event_id,event_type,last_error FROM outbox WHERE status='FAILED'` | 修复根因后手工把行重置为 `PENDING`（脚本见 §3） |
| `RelayRetrySpike` | RabbitMQ 容器日志、`outbox.last_error` | broker 不稳 → 等恢复；确认 relay 会自动追平 |
| `ConsumerHandlerFailures` | `<queue>.dlq` 深度、consumer 日志 | 转 §6 |
| `RedisCacheErrors` | `/health/degraded`、`http_request_duration_seconds` | 缓存 fail-open 是设计行为，重点看 DB 是否被拖垮；Redis 恢复后自动回填 |
| `DBPoolSaturation` | 慢查询日志、`db_pool_overflow` | 转 §4 |
| `DBPoolOverflowInUse` | 是否有长事务/连接泄漏 | 先看 `SHOW PROCESSLIST`，再决定是否临时调大 `pool_size` |

## 3. outbox 积压 / 投递失败

```sql
-- 积压分布
SELECT status, COUNT(*) FROM outbox GROUP BY status;
-- 最近失败原因
SELECT event_id, event_type, retry_count, last_error
  FROM outbox WHERE status <> 'SENT' ORDER BY id DESC LIMIT 20;
```

- **PENDING 堆积**：先确认 `celery-beat` 在跑（`relay-outbox` 每 5s）、
  `celery-worker` 在消费、RabbitMQ 健康。手工触发一轮：
  `make task-relay`。
- **FAILED**：根因修好后重置：

  ```sql
  UPDATE outbox SET status='PENDING', retry_count=0, next_attempt_at=NULL
   WHERE event_id='<id>';
  ```

  不要直接改成 SENT——那等于假装消息发出去了。
- relay 是**至少一次**投递：重复投递由消费者的 `processed_events` 去重，
  不需要人工处理。

## 4. 数据库慢 / 连接池满

1. `db_pool_checked_out` 接近 `db_pool_size + db_pool_overflow` → 有慢查询或
   长事务。
2. 看慢查询：MySQL 侧 `slow_query_log`（compose 已开，阈值 0.1s）；
   本地临时开：`SET GLOBAL slow_query_log=ON; SET GLOBAL long_query_time=0.1;`
3. 看锁：`SELECT * FROM performance_schema.data_lock_waits;`
4. 应急：调大 `pool_size`（默认 20/overflow 10）只能缓解排队，不能解决
   慢查询；**先定位 SQL**。
5. 下单路径的已知写放大：被拒订单会另起事务落 `REJECTED`（见
   `docs/perf-load.md`），高拒绝率时这是预期成本。

## 5. Redis 挂了

预期行为：闸门 fail-open、商品缓存直查 DB、限购预检跳过、投影停止更新。
**正确性不受影响，只是变慢。**

1. 确认：`/health/degraded` 的 `redis` 字段；`cache_lookups_total{state="error"}`。
2. 恢复 Redis 后：
   - 进程内缺失检测协程每 60s 补投影；
   - 也可手工：`python -m app.scripts.rebuild --missing`（补缺失 Key）
     或 `--all`（全量重建，带 version 校验）。
3. 校验投影没有偏低：
   `python -c "import asyncio; from app.services.projection import StockProjection; ..."`
   或在 Python REPL 里调用 `find_understated()`。

## 6. 消费者失败 / DLQ

```bash
# 看队列深度（管理 UI 也可）
docker exec ecommerce-chaos-rabbitmq rabbitmqctl list_queues name messages
```

- 消息进 `<queue>.dlq` 说明 handler 抛异常且 nack(requeue=False)。
- 常见原因：码池不足（补码后重放）、订单数据异常（人工核对该单）。
- 重放步骤（确认根因已修复后）：从 DLQ 取一条 → 重新投递到
  `ecommerce.events`，routing key 用原 `type`；消费者会按 `event_id` 去重，
  重复投递是安全的。
- **不要**把 `processed_events` 的记录删掉再重放——那会让同一事件再产生
  一次副作用。

## 7. 支付卡在 PAYING

`pay_timeout` 每 10s 扫一次，按网关结果决定「重试结算」还是「退回
RESERVED」；网关不可达时保持 PAYING（宁可多等一轮）。手工触发：
`make task-close-expired`。

排查：`SELECT order_no,pay_deadline FROM orders WHERE state='PAYING'`，
再看网关桩/回调日志。**不要手工把 PAYING 改成 PAID**——库存结算没有执行，
会直接破坏 `sold` 与订单的一致性。

## 8. 部署与回滚

- 迁移：`alembic upgrade head`；回滚一版：`alembic downgrade -1`（每个
  迁移都有 downgrade，CI 会跑一遍）。
- 版本：每个里程碑打 tag（`v5.0-m1` … `v5.0-m6`），回滚优先回到 tag，
  而不是反向改代码。
- 容器：`docker compose up -d --wait`；只起依赖：`make mq`。

## 9. 演练与演示

```bash
# 故障演练（需要 Docker；用系统 Python，见下）
python -m scripts.chaos --scenario rabbit-down --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario redis-down  --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario restore

# 五分钟业务演示（需要服务已启动）
python -m scripts.demo --base-url http://127.0.0.1:8000
```

> 本机若用 IDE 自带的 Python 启动脚本，可能出现「Python 子进程无法访问
> Docker 命名管道」；`scripts/chaos.py` 只依赖标准库，用系统 Python
> （`D:\python\python.exe`）执行即可。应用本身与 Docker 无关。

## 10. 一页速查

```bash
make check                 # lint + 格式 + 迁移漂移 + 全部测试（与 CI 一致）
make test                  # 只跑测试
make db-init && make migrate
make dev                   # 本机起服务
make worker / beat / consumer
make task-relay            # 手工投递 outbox
make task-close-expired    # 手工跑超时关单/支付超时
make demo                  # 五分钟演示（需先 make dev）
make logs / ps             # compose 状态
```