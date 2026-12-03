# 查询性能验证（T06 商品域 / T10 订单域）

验证目标：在**十万级**数据下，列表与详情查询走索引、无全表扫描、无慢查询。
小表上 MySQL 一律全表扫描，`EXPLAIN` 看不出任何问题——所以必须先灌真实量级的数据。

## 数据规模

```
products   100,000   5 个分类轮转，10% 为 OFF_SALE
skus       200,000   每个商品 2 个规格
```

生成方式：`python -m scripts.seed_products --count 100000 --skus 2`（26 秒，直接 SQL 批量插入）

## 索引设计

| 索引 | 列 | 对应查询 |
|---|---|---|
| `idx_products_category_status_created` | `(category, status, created_at, id)` | 分类页：`WHERE category=? AND status=? ORDER BY created_at DESC` |
| `idx_products_status_created` | `(status, created_at, id)` | 首页：`WHERE status=? ORDER BY created_at DESC` |
| `ix_skus_product_id` | `(product_id)` | 商品详情页取 SKU |

**为什么索引里带 `created_at` 和 `id`**：排序键在索引里，MySQL 可以直接按索引顺序
取前 20 行就停，不需要把整个结果集读出来再 filesort。带上 `id` 是因为分页排序是
`created_at DESC, id DESC`——只索引 `created_at` 的话，同一秒的记录无法保证稳定顺序，
分页仍可能产生临时表。

**为什么不用 `DESC` 索引**：MySQL 8 的 backward index scan 可以直接反向遍历升序索引，
`ORDER BY created_at DESC, id DESC` 不会产生 filesort（下面 `Extra` 列的
`Backward index scan` 就是证据）。升序写法更简单，迁移也可移植。

## EXPLAIN 结果

```
category+status 分页
  table=products  type=ref  key=idx_products_category_status_created
  rows=18656      Extra=Using where; Backward index scan

仅 status 分页
  table=products  type=ref  key=idx_products_status_created
  rows=49486      Extra=Using where; Backward index scan

按 product_id 查 SKU
  table=skus      type=ref  key=ix_skus_product_id
  rows=2          Extra=Using where
```

三条全部 `type=ref`，**没有 `ALL`**。

`rows` 看起来大（18656）是优化器的估算值，不是实际读取行数——`LIMIT 20` 加上
索引有序，实际只读 20 行左右。这从下面的实际耗时能看出来。

## 实际耗时

`EXPLAIN ANALYZE`（服务器端，不含网络与驱动开销）：

```
category+status 分页    0.295 ms
仅 status 分页          1.150 ms
```

客户端侧 200 次混合查询（含 Python/SQLAlchemy 开销）：

```
p50 = 0.77 ms    p99 = 14.19 ms    max = 16.08 ms
```

p99 偏高是客户端开销（连接复用、结果集反序列化），服务器端仍是 1ms 级。

## 慢查询验证

`long_query_time = 0.01`（10ms）下跑 200 次业务查询：

```
慢查询日志增长: 0 字节
```

**对照组**（证明日志本身在工作，不是「没开所以没记录」）：

```sql
SELECT COUNT(*) FROM products WHERE name LIKE '%000001%';
```

```
全表扫描 EXPLAIN: type=ALL  key=None  rows=98972
全表扫描耗时:     62.9 ms
日志记录:         Query_time: 0.062495  Rows_examined: 100000
```

结论：慢查询管道正常，业务查询确实都低于 10ms。

## 如何复现

```bash
cd backend
python -m alembic upgrade head
python -m scripts.seed_products --count 100000 --skus 2
```

慢查询日志需要在 MySQL 侧临时开启（本机默认 `OFF`）：

```sql
SET GLOBAL slow_query_log = ON;
SET GLOBAL long_query_time = 0.01;
-- 验证完记得关掉
SET GLOBAL slow_query_log = OFF;
```

## 遗留问题

- 本机 MySQL 的 `slow_query_log` 是运行期 `SET GLOBAL` 打开的，重启即失效。
  Docker 环境里已经写进 `docker-compose.yml` 的 `command`（`--slow-query-log=ON
  --long-query-time=0.1`），不需要手工设置。

---

# 订单域性能验证（T10）

「我的订单」是唯一一个**按用户过滤 + 按时间倒序**的列表，也是最容易在数据量上来
之后变慢的查询。验证放在 T10，因为 `orders` 表到 T07 才建，这里才第一次有数据可灌。

## 数据规模

```
orders       100,000   1000 个用户 × 100 单
order_items  100,000   每单 1 个 SKU
```

生成方式：`python -m scripts.seed_orders --count 100000 --users 1000`（14 秒）

**状态只取 `CANCELLED` / `REJECTED`**：这两种状态不参与库存守恒式（§4.6 的不变式
②③ 都把它们的订单排除在外），所以灌数据不会污染对账。如果灌 `PAID`，不变式 ③
（`sold == SUM(PAID 的数量)`）立刻为假，之后每次对账都会报一批假警。
索引性能与状态分布无关，没有必要为此破坏一致性。

## 索引设计

```sql
idx_user_created (user_id, created_at)
```

对应查询：

```sql
SELECT ... FROM orders
 WHERE user_id = ?
 ORDER BY created_at DESC, order_no DESC
 LIMIT 20 OFFSET 20;
```

**为什么只建两列就够**：`orders` 的主键是 `order_no`，InnoDB 的二级索引会自动把
主键追加到末尾，所以这个索引物理上是 `(user_id, created_at, order_no)`。
`ORDER BY created_at DESC, order_no DESC` 正好是它的完整倒序——backward index
scan 一次遍历就能取到有序结果，**没有 filesort**。

这一点必须实测确认，不能靠推理：如果 `order_no` 不在索引里，MySQL 会退化成
「用索引筛出该用户的全部订单 → 临时表排序 → 取 20 行」。我单独造了 5 条
`created_at` 完全相同的订单验证排序键确实生效（返回顺序与 `order_no DESC` 一致）。

**分页为什么必须带 `order_no` 做第二排序键**：毫秒精度下同一用户连续下单很可能
落在同一毫秒，只按 `created_at` 排序时这些订单的相对顺序由执行计划决定，翻页会
出现「第 1 页和第 2 页都有它」，或者两页都漏掉它。

## EXPLAIN 结果

```
table=orders  type=ref  key=idx_user_created  rows=100
Extra=Using where; Backward index scan
```

`type=ref`（非 `ALL`），`key` 命中 `idx_user_created`，无 `Using filesort`。

`EXPLAIN ANALYZE`：

```
-> Limit/Offset: 20/20 row(s)  (actual time=0.177..0.251 rows=20)
    -> Filter: (orders.user_id = '...')  (actual time=0.098..0.249 rows=40)
        -> Index lookup on orders using idx_user_created (user_id='...') (reverse)
             (actual time=0.097..0.241 rows=40)
```

取 `page=2&size=20` 实际只读了 40 行（前 20 行丢弃），不是 100 行全读。

## 实际耗时

客户端侧 50 次（含 Python / SQLAlchemy / 驱动开销）：

```
p50 = 0.56 ms    p99 = 2.36 ms    max = 2.44 ms
```

**门槛是 10ms，实测 p99 2.36ms。**

## 如何复现

```bash
cd backend
python -m alembic upgrade head
python -m scripts.seed_orders --count 100000 --users 1000
```

> `seed_orders` 会优先用 `users` 表里的真实用户；表为空时退化成合成 UUID。
> 要用接口验证（而不是裸 SQL），先造几个能登录的用户。
