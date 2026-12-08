"""Celery 应用与 beat 调度（§8）。

**broker 用 Redis 的 0 号库，不是 RabbitMQ。** 两个原因：

1. 业务缓存占 1 号库，Celery 占 0 号库。两边都可能 `FLUSHDB`，同库会
   互相误伤——这是 `.env` 一开始就定下的分工。
2. RabbitMQ 是 §7 业务事件（outbox）的通道，语义是「不能丢」。这里跑的
   是「每 10 秒扫一次」的幂等扫描，错过一轮下一轮补上就能收敛。两类流量
   混进同一个 broker，某天 outbox 积压会把 beat 的调度消息饿在后面。

**任务结果不落盘**：两个任务都返回一个计数，没有调用方等着拿。存进
result backend 只会让 0 号库慢慢长胖，所以 `task_ignore_result=True`。
"""

from celery import Celery

from app.config import settings

celery_app = Celery(
    "ecommerce",
    broker=settings.celery_broker_url,
    include=["app.tasks.close_expired", "app.tasks.relay"],
)

celery_app.conf.update(
    # 容器和 MySQL 都是东八区。开着 UTC 会让 beat 的调度时间与日志对不上，
    # 排查「为什么 03:00 的任务没跑」时先要换算一遍时区。
    timezone="Asia/Shanghai",
    enable_utc=False,
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_ignore_result=True,
    # 单轮扫描超过 5 分钟说明卡住了（正常是几十毫秒）。硬超时杀掉进程，
    # 让下一次 beat 重新触发——比一个僵住的 worker 悄悄吃掉队列好。
    task_time_limit=300,
    task_soft_time_limit=240,
    # 扫描任务幂等，但 `acks_late` 会在 worker 崩溃时把同一批重跑一遍。
    # 重跑本身无害（条件更新兜底），代价只是几次无用 UPDATE；
    # 反过来 `acks_late=False` 在崩溃时会丢一轮，10 秒后就补上了。
    # 这里选「不丢」：投递成本低，丢一轮的排查成本高。
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    # 长期跑会累积内存（SQLAlchemy 的 identity map、Redis 的脚本缓存），
    # 定期换子进程比事后查内存泄漏便宜。
    worker_max_tasks_per_child=200,
    beat_schedule={
        "close-expired-orders": {
            "task": "app.tasks.close_expired.close_expired_task",
            "schedule": 10.0,
        },
        "pay-timeout-orders": {
            "task": "app.tasks.close_expired.pay_timeout_task",
            "schedule": 10.0,
        },
        # 事件投递延迟目标 < 5s：业务侧已经 commit，用户不等待它，
        # 但发码/通知的时延不能比支付回包慢太多。
        "relay-outbox": {
            "task": "app.tasks.relay.relay_outbox_task",
            "schedule": 5.0,
        },
    },
)
