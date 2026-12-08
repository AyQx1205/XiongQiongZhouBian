"""单体应用配置。

T01 只保留基础设施必需的字段；T02 搬迁 user 模块时再补 JWT/缓存相关项。
"""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # Application
    app_name: str = "ecommerce-backend"
    debug: bool = False

    # Infrastructure
    database_url: str
    # 测试专用库。放在 Settings 里是为了让 init_db.py 能一并创建它，
    # 否则第一次跑 pytest 会因为「库不存在」而失败。
    test_database_url: str | None = None
    redis_url: str = "redis://localhost:6379/0"
    # 不用 guest：RabbitMQ 的 guest 默认只能 loopback 连接，容器网络里
    # app 的来源 IP 不是 127.0.0.1，会被 broker 直接拒绝。统一用普通账号。
    rabbitmq_url: str = "amqp://ecommerce:ecommerce@127.0.0.1:5672/"

    # Celery（T12 定时扫描）
    # 用 Redis 的 0 号库，业务缓存用 1 号库（见 .env 里的注释）：
    # 两边都可能 FLUSHDB，同库会互相误伤。
    # 不用 RabbitMQ 做 broker：那是 §7 业务事件的通道，语义是「不能丢」；
    # Celery 这里只跑「10 秒扫一次」的幂等扫描，错过一次 10 秒后再说。
    # 两类流量混进同一个 broker，outbox 积压时会把 beat 的调度饿死。
    celery_broker_url: str = "redis://127.0.0.1:6379/0"

    # Security（T02 启用）
    secret_key: str = "insecure-dev-only"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7

    # Payment（T11 支付桩）
    # 回调端点的验签密钥。真实网关是「用商户私钥签、我方用公钥验」，
    # 桩里退化成共享密钥——形状对了，换实现时只改 `_verify_signature`。
    payment_callback_secret: str = "stub-callback-secret"

    # 虚拟道具兑换码的哈希盐。**不要复用 SECRET_KEY**：将来轮换 JWT 密钥
    # 不该让整库兑换码失效。生产必须从密钥管理注入。
    virtual_code_pepper: str = "dev-code-pepper"

    # 核销频率限制（Redis 固定窗口）。10 次/分钟对正常用户足够，
    # 同时把「拿一个码反复猜」的成本抬到不可接受。
    redeem_rate_limit: int = 10
    redeem_rate_window_seconds: int = 60

    # 限购与地址风控（M4）
    # 收货地址只存哈希；盐独立于其他密钥，便于单独轮换。
    address_pepper: str = "dev-address-pepper"
    # 同一地址关联的账号数达到该值即拒绝下单（人工审核入口后置）
    risk_address_user_limit: int = 3
    risk_address_window_days: int = 30

    # 盲盒抽盒种子（M5）。抽盒结果 = HMAC(secret, order_no:sku:seq)，
    # 保证服务端可复算、客户端不可预测。种子本身落库，轮换密钥不影响复盘。
    draw_seed_secret: str = "dev-draw-seed"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
