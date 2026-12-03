-- 投影写：Key 不存在时绝不创建。
--
-- KEYS[1] = stock:{sku_id}
-- ARGV[1] = delta（负数为扣减，正数为归还）
--
-- 返回值：
--    -1   Key 不存在 → 什么都没做（该 SKU 已处于 fail-open 状态）
--     n   扣减/归还后的新值
--
-- 为什么不能直接 DECRBY：Redis 对不存在的 Key 会把 DECRBY 当成 0-5 = -5，
-- 于是创建一个负数 Key。之后闸门读到 -5，`-5 < 5` 成立 → 终局拒绝该 SKU
-- 的所有请求，直到有人手动重建。一个"清理动作"反而制造了"永久误拒"。
--
-- 为什么用 INCRBY 而不是分两个命令：扣减传负数即可，一个脚本覆盖两个方向。

if redis.call('EXISTS', KEYS[1]) == 0 then
  return -1
end

return redis.call('INCRBY', KEYS[1], ARGV[1])
