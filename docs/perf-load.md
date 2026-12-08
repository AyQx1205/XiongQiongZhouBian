# 压测报告（v5 M6）

> 目的：验证**正确性**在并发下成立，并给出一条可复现的延迟基线；
> 不是容量承诺。所有数字都来自本机单进程，复现方式见文末。

## 环境

| 项 | 值 |
|---|---|
| 机器 | Windows 11，本地开发机（客户端与被测服务同机） |
| 服务 | uvicorn 单进程（`app.main:app`），端口 8010 |
| MySQL | 本机 8.4，独立库 `ecommerce_loadtest` |
| Redis | 本机 6379，独立 DB 2 |
| 数据 | 1 个商品 / 1 个 SKU / 库存 100 / 200 个独立用户 |
| 客户端 | `backend/loadtest/flash_sale.py`（httpx + asyncio） |

**同机压测的含义**：客户端和服务抢同一份 CPU，且应用内每个请求都写一条
JSON 访问日志。下面的延迟包含这部分开销，真实部署（客户端在另一台机器）
的延迟会更低，但**结论方向不变**。

## 场景 A：200 并发抢 100 件

```bash
python -m loadtest.prepare --stock 100 --users 200 --out loadtest/data.json
python -m loadtest.flash_sale --requests 200 --concurrency 200 \
    --config loadtest/data.json --report loadtest/flash_sale_200.json
```

| 指标 | 值 |
|---|---|
| 请求数 | 200 |
| HTTP 201 / 409 | **100 / 100** |
| 耗时 | 2.07 s |
| 吞吐 | 96.6 req/s |
| p50 / p95 / p99 | 1182.9 / 1771.6 / 1832.9 ms |
| 库存（total / available / reserved / sold） | 100 / 0 / 100 / 0 |
| 订单状态 | RESERVED 100，REJECTED 100 |

**正确性结论**：成交恰好 100 单、超卖 0、守恒式成立、失败请求全部落到
`REJECTED`（用户投诉时可查单号）。

## 场景 B：30 并发抢 100 件（对照）

| 指标 | 值 |
|---|---|
| 请求数 | 200 |
| HTTP 201 / 409 | 100 / 100 |
| 吞吐 | 87.5 req/s |
| p50 / p95 / p99 | 1009.6 / 2034.8 / 2099.0 ms |

30 并发与 200 并发的 P99 几乎一致，说明瓶颈**不是连接数**，而是数据库
串行化的提交：

1. 100 个成功订单各一次 `COMMIT`（库存行争用本身就是串行的）；
2. 100 个被拒请求在 `_record_rejected()` 里**另起事务**落一条 `REJECTED`
   订单——这是 100 次额外提交。

本地 MySQL 每次 durable commit 约 5–10ms，200 次提交 ≈ 1–2s，与实测吻合。

> **取舍**：留痕是「用户投诉时能查到原因」的代价。如果目标是纯吞吐，可以
> 把留痕改成异步（塞进 outbox/队列，由消费者落库），代价是拒绝原因延迟
> 可见。当前选择是**可解释性优先**，并把这个代价写在这里，而不是装作没有。

## 场景 C：读多混合（缓存 + 列表）

```bash
python -m loadtest.mixed_read --duration 10 --concurrency 10 \
    --config loadtest/data.json --report loadtest/mixed_read_10.json
```

| 并发 | 请求数 | 吞吐 | p50 | p95 | p99 |
|---|---|---|---|---|---|
| 10 | 2010 | 201.7 req/s | **29.0 ms** | 162.8 ms | 311.8 ms |
| 50 | 1446 | 143.2 req/s | 253.8 ms | 949.0 ms | 1401.2 ms |

- 商品详情 1214 次、列表 796 次，全部 200；缓存命中率约 99.9%
  （`cache_lookups_total{state="hit"} 871 / miss 1`）。
- 单次缓存命中的直连实测约 **9ms**（PowerShell 串行请求，含客户端开销）。
- 50 并发时 P50 跳到 254ms，是**同机 50 个 asyncio worker 与服务进程抢
  CPU + 每请求同步写日志**的结果；把客户端降到 10 并发后 P50 回到 29ms。

**结论**：读路径的延迟由客户端与日志决定，不是缓存或索引。生产部署应把
访问日志改异步或采样，并把压测客户端放到另一台机器。

## 可复现步骤

```bash
# 1. 独立库（不要用开发库）
cd backend
export DATABASE_URL='mysql+asyncmy://root:***@127.0.0.1:3306/ecommerce_loadtest?charset=utf8mb4'
python -m scripts.init_db && python -m alembic upgrade head

# 2. 起服务（独立端口，避免占用 8000）
python -m uvicorn app.main:app --port 8010

# 3. 造数据 → 压测 → 读路径
python -m loadtest.prepare --stock 100 --users 200 --out loadtest/data.json
python -m loadtest.flash_sale --requests 200 --concurrency 200 \
    --config loadtest/data.json --report loadtest/flash_sale_200.json
python -m loadtest.mixed_read --duration 10 --concurrency 10 \
    --config loadtest/data.json --report loadtest/mixed_read_10.json
```

脚本退出码非 0 表示守恒/成交数校验失败——可以直接接进 CI 的 nightly。

## 没有验证到的

- 多进程/多实例（uvicorn workers、多个 app 容器）下的表现；
- 跨机网络延迟与真实网关；
- 支付、发码、开盒在压测规模下的表现（功能链路有集成测试，但没有压测量级）。