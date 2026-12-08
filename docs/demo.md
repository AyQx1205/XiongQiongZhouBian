# 五分钟演示

目标：在 5 分钟内把「限量发售」这条链路的正确性讲清楚，而不是只展示接口。
所有数据由脚本现造，不依赖预置 fixture。

## 0. 准备（1 分钟）

```bash
# 依赖：MySQL 3306 / Redis 6379 / RabbitMQ 5672
cd backend
python -m scripts.init_db
python -m alembic upgrade head
python -m uvicorn app.main:app --port 8000
```

另一个终端：

```bash
cd backend
python -m scripts.demo --base-url http://127.0.0.1:8000
```

## 1. 脚本输出对应讲什么

| 输出 | 讲解点 |
|---|---|
| `[2/8] 下单盲盒：201 RESERVED` | 下单不是「扣库存 + 写订单」两步，而是一个事务：幂等键、价格快照、限购、扣减、状态机、盲盒抽款全部一起提交 |
| `[3/8] 同 Idempotency-Key 重试：200 同一单=True` | 重放先于闸门：售罄后重试也必须拿回原单，而不是 409 |
| `[4/8] 限购 2 件：第 3 单 409 PURCHASE_LIMIT_EXCEEDED` | 限购按**商品**聚合，Redis 只做前置拒绝，数据库是最终裁决 |
| `[5/8] 支付 200 → 开盒 revealed=True 抽到=[...]` | 抽盒在预占时完成、支付后才揭示；seed 落库，可复盘 |
| `[6/8] outbox 待投递 = 1` | 事件与支付同一事务：支付提交了，事件一定在；支付回滚，事件一定不在 |
| `[7/8] relay 投递：{'sent': 2}` | relay 用租约认领 + publisher confirms，broker 确认后才标 SENT |
| `[8/8] 消费 2 条消息 → 发码 2 个` | 消费端按 `(consumer, event_id)` 去重；发码用序列号池，不超发 |
| 核销：首次 200，重复 409 | 核销一次性：锁定读 + 状态迁移，并发下第二个请求排队后看到 REDEEMED |

## 2. 现场补充（各 20 秒）

```bash
# 指标：outbox 积压、消费者结果、连接池
curl -s localhost:8000/metrics | grep -E 'outbox_|consumer_events|db_pool'

# 概率公示（demo 脚本创建的商品 id 在输出里）
curl -s localhost:8000/api/v1/products/<box_product_id>/odds

# 复盘任意一笔抽盒
python -m scripts.replay_draws --order <order_no>
```

## 3. 故障演练（可选，各 1 分钟）

```bash
python -m scripts.chaos --scenario rabbit-down --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario redis-down  --base-url http://127.0.0.1:8011
python -m scripts.chaos --scenario restore
```

讲解点：软依赖挂掉时 `/health/ready` 仍是 200（LB 不摘流量），
`/health/degraded` 变红；Redis 挂了商品接口仍能从 DB 返回；恢复后自动重建。

## 4. 收尾

```bash
# demo 数据以 demo- 开头的邮箱 / 「演示 ·」开头的商品标记，可按需清理：
#   DELETE FROM users WHERE email LIKE 'demo-%@example.com';
# 或直接重建开发库（谨慎）：alembic downgrade base && alembic upgrade head
```

## 5. 常见问题

- **401**：`SECRET_KEY` 在服务进程与脚本进程必须一致（都读同一个 `.env`）。
- **开盒 revealed=false**：订单还没支付；`/box` 只对 PAID 之后返回结果。
- **发码 0 个**：确认 payload 里的 SKU 有 `virtual_code_pools` 记录；
  没有池子的 SKU 会被当作实物跳过。
- **demo 脚本卡在 relay**：RabbitMQ 不可达；先看 `/health/degraded`。