-- 固定窗口限流：第一次请求设置过期时间，之后只自增。
--
-- KEYS[1] = rl:{scope}:{subject}
-- ARGV[1] = 窗口秒数
--
-- 返回当前窗口内的计数（含本次）。
--
-- 为什么不用「先 GET 再 INCR」：两条命令之间没有任何原子性，并发下计数
-- 会漏；这里 INCR + EXPIRE 在同一个脚本里执行，Redis 单线程保证原子。
-- 固定窗口的边界效应（窗口切换瞬间允许 2 倍流量）对「防爆破」足够，
-- 滑动窗口要维护 ZSET，成本高一个数量级，收益不匹配。

local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return current