from datetime import datetime, timedelta, timezone

import bcrypt
from jose import jwt

from app.config import settings
from app.core.constants import MAX_PASSWORD_BYTES


def hash_password(password: str) -> str:
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password.encode("utf-8"), salt).decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """校验密码。

    bcrypt 5.x 对超过 72 字节的输入直接抛 `ValueError`，非法哈希也会抛。
    这里统一折成 `False`：对调用方来说「密码不对」和「哈希损坏」都是
    「凭证无效」，都不该把登录接口变成 500。
    """
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8"),
            hashed_password.encode("utf-8"),
        )
    except ValueError:
        return False


def password_too_long(password: str) -> bool:
    """按 UTF-8 字节判断，而不是字符数（见 `core.constants`）。"""
    return len(password.encode("utf-8")) > MAX_PASSWORD_BYTES


def create_access_token(user_id: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=settings.access_token_expire_minutes
    )
    payload = {
        "sub": user_id,
        "exp": expire,
        "type": "access",
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


def create_refresh_token(user_id: str) -> str:
    expire = datetime.now(timezone.utc) + timedelta(
        days=settings.refresh_token_expire_days
    )
    payload = {
        "sub": user_id,
        "exp": expire,
        "type": "refresh",
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)
