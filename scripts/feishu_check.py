#!/usr/bin/env python3
"""飞书多维表格连通性自检：读 backend/.env → 换 tenant token → 解析 wiki 节点 → 打印列名与类型。

    backend/.venv/bin/python scripts/feishu_check.py

只读不写：成功说明凭据、权限、协作者、列名都对了，可以开始真发。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1] / "backend"
os.chdir(BACKEND)
sys.path.insert(0, str(BACKEND))

from app.services import feishu_bitable  # noqa: E402


async def main() -> int:
    info = await feishu_bitable.describe()
    print(json.dumps(info, ensure_ascii=False, indent=2, default=str))
    if not info.get("enabled"):
        print("\n未配置：在 backend/.env 填 FEISHU_APP_ID / FEISHU_APP_SECRET 后重跑。")
        return 1
    print("\n自检通过：表格可写。素材群发成功后会自动写入一行。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:  # noqa: BLE001 - 自检脚本直接报错更直观
        print(f"\n自检失败：{type(exc).__name__}: {exc}")
        raise SystemExit(2)
