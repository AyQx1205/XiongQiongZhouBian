-- 只读闸门：零写命令。
--
-- KEYS[1] = stock:{sku_id}
-- ARGV[1] = 需要的数量
--
-- 返回值约定：
--    -1   Key 不存在 / 值不可解析 → fail-open，请求照常走 DB
--     0   可用量不足 → **终局拒绝**，不查 DB（削峰就发生在这里）
--     1   看起来够 → **不采信**，仍由 MySQL 的 `WHERE available >= N` 裁决
--
-- 为什么"否决即终局"是安全的见 §4.4.1：投影只在 COMMIT 之后扣减，
-- 所以恒有 Redis >= MySQL。Redis 说不够，真实库存一定不够。
--
-- 注意：这个脚本里绝不能出现 DECRBY / INCRBY / SET / DEL。
-- 一旦写，Redis 就参与了状态变更，MySQL 失败时库存会永久错账且没有回补路径。

local v = redis.call('GET', KEYS[1])
if not v then
  return -1
end

local available = tonumber(v)
if available == nil then
  return -1
end

if available < tonumber(ARGV[1]) then
  return 0
end

return 1
