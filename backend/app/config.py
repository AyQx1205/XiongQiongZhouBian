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
    rabbitmq_url: str = "amqp://guest:guest@localhost:5672/"

    # Security（T02 启用）
    secret_key: str = "insecure-dev-only"
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 7

    # Payment（T11 支付桩）
    # 回调端点的验签密钥。真实网关是「用商户私钥签、我方用公钥验」，
    # 桩里退化成共享密钥——形状对了，换实现时只改 `_verify_signature`。
    payment_callback_secret: str = "stub-callback-secret"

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
