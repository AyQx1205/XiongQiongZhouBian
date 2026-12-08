"""导入虚拟道具兑换码。

用法：

    python -m scripts.import_codes --sku <uuid> --file codes.txt --name "限定皮肤"
    python -m scripts.import_codes --sku <uuid> --file codes.csv --dry-run

文件格式：一行一个码；空行与 `#` 开头忽略；单列 CSV 的 `code` 表头会被跳过。
重复码（文件内或库里已有）静默忽略，输出「读取 / 去重 / 新增 / 已存在」。
"""

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

from app.database import SessionLocal, engine
from app.services.virtual import import_codes


def _read_codes(path: Path) -> list[str]:
    codes: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower() == "code":  # 单列 CSV 表头
            continue
        codes.append(line.split(",")[0].strip())
    return codes


async def main() -> int:
    parser = argparse.ArgumentParser(description="导入虚拟道具兑换码池")
    parser.add_argument("--sku", required=True, type=uuid.UUID, help="SKU ID")
    parser.add_argument("--file", required=True, type=Path, help="码文件")
    parser.add_argument("--name", default=None, help="池子名称（便于运维识别）")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args()

    if not args.file.is_file():
        print(f"文件不存在：{args.file}", file=sys.stderr)
        return 2

    codes = _read_codes(args.file)
    unique = set(codes)
    if args.dry_run:
        print(f"读取 {len(codes)} 行 / 去重后 {len(unique)} 条（未写库）")
        return 0

    try:
        async with SessionLocal() as session:
            result = await import_codes(
                session, sku_id=args.sku, codes=codes, name=args.name
            )
            await session.commit()
    finally:
        await engine.dispose()

    print(
        f"读取 {result.read} / 去重 {result.unique} / "
        f"新增 {result.inserted} / 已存在 {result.duplicates}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
