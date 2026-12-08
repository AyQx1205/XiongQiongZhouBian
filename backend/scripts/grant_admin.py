"""授予 / 撤销管理员角色。

    python -m scripts.grant_admin --email admin@example.com
    python -m scripts.grant_admin --email admin@example.com --revoke

管理员是「运维动作」而不是注册流程的一部分：没有邀请码/审核之前，
任何自助升级入口都是提权漏洞。
"""

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.database import SessionLocal, engine
from app.models.user import User, UserRole


async def main() -> int:
    parser = argparse.ArgumentParser(description="授予/撤销管理员角色")
    parser.add_argument("--email", required=True, help="用户邮箱")
    parser.add_argument("--revoke", action="store_true", help="撤销管理员（降回 USER）")
    args = parser.parse_args()

    target_role = UserRole.USER if args.revoke else UserRole.ADMIN
    try:
        async with SessionLocal() as session:
            user = await session.scalar(select(User).where(User.email == args.email))
            if user is None:
                print(f"用户不存在：{args.email}", file=sys.stderr)
                return 2
            user.role = target_role
            await session.commit()
            print(f"ok  {args.email} -> {target_role.value}")
            return 0
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
