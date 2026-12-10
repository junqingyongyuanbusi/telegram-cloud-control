#!/usr/bin/env python3
"""版本号递增与同步工具（仅依赖 Python 标准库）。

规则（真源为仓库根 VERSION）：
- 里程碑版本：0.7.0 / 0.8.0 / 1.0.0（patch == 0，同步更新 frontend/package.json 与 package-lock.json）
- 日常提交：0.7.0 -> 0.7.01 -> 0.7.02 -> ... -> 0.7.99 -> 0.8.0
  （仅更新 VERSION；满 99 进位到下一个次版本 *.0 时同步前端 package 文件）

用法：
    python3 scripts/bump_version.py --show
    python3 scripts/bump_version.py --next
    python3 scripts/bump_version.py --set 0.7.0
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import List, Tuple

ROOT = Path(__file__).resolve().parents[1]
VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def parse_version(raw: str) -> Tuple[int, int, int]:
    """解析 X.Y.Z 版本串（允许 patch 带前导零，如 0.7.01）。"""
    text = raw.strip()
    if text.startswith(("v", "V")):
        text = text[1:]
    match = VERSION_RE.match(text)
    if not match:
        raise ValueError(f"非法版本号：{raw!r}（期望格式如 0.7.0 或 0.7.01）")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def format_version(major: int, minor: int, patch: int) -> str:
    """格式化版本：patch == 0 写作 X.Y.0；其余按两位补零写作 X.Y.01~X.Y.99。"""
    if patch < 0:
        raise ValueError(f"patch 不能为负：{patch}")
    if patch == 0:
        return f"{major}.{minor}.0"
    return f"{major}.{minor}.{patch:02d}"


def next_version(raw: str) -> str:
    """按 0.7.0 -> 0.7.01 -> ... -> 0.7.99 -> 0.8.0 规则递增。"""
    major, minor, patch = parse_version(raw)
    if patch >= 99:
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1:02d}"


def is_milestone(raw: str) -> bool:
    """patch == 0 的版本（如 0.7.0、0.8.0）视为次/主版本里程碑。"""
    _, _, patch = parse_version(raw)
    return patch == 0


def semver_version(raw: str) -> str:
    """转为合法 SemVer（去掉前导零，供 package.json 使用）。"""
    major, minor, patch = parse_version(raw)
    return f"{major}.{minor}.{patch}"


def read_version_file(root: Path = ROOT) -> str:
    return (root / "VERSION").read_text(encoding="utf-8").strip()


def write_version_file(version: str, root: Path = ROOT) -> Path:
    # 校验格式后再落盘
    parse_version(version)
    target = root / "VERSION"
    target.write_text(f"{version}\n", encoding="utf-8")
    return target


def _replace_json_top_version(path: Path, version: str) -> bool:
    """仅替换 JSON 顶层（以及 package-lock.json 的 packages[""]）的 version 字段，尽量保持原格式。"""
    if not path.is_file():
        return False
    original = path.read_text(encoding="utf-8")
    data = json.loads(original)
    changed = False

    if data.get("version") != version:
        data["version"] = version
        changed = True
    packages = data.get("packages")
    if isinstance(packages, dict) and isinstance(packages.get(""), dict):
        if packages[""].get("version") != version:
            packages[""]["version"] = version
            changed = True

    if not changed:
        return False

    # 使用局部正则替换保留原始缩进与键序；回退到 json.dumps 保底
    updated = re.sub(
        r'^(\s*"version"\s*:\s*")([^"]+)(")',
        lambda m: f'{m.group(1)}{version}{m.group(3)}',
        original,
        count=2 if isinstance(packages, dict) and "" in packages else 1,
        flags=re.MULTILINE,
    )
    try:
        parsed = json.loads(updated)
        top_ok = parsed.get("version") == version
        root_pkg_ok = (
            not isinstance(parsed.get("packages"), dict)
            or "" not in parsed["packages"]
            or parsed["packages"][""].get("version") == version
        )
        if not (top_ok and root_pkg_ok):
            updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    except json.JSONDecodeError:
        updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    path.write_text(updated, encoding="utf-8")
    return True


def sync_frontend_packages(version: str, root: Path = ROOT) -> List[Path]:
    """把合法 SemVer 同步写入 frontend/package.json 与 frontend/package-lock.json。"""
    sv = semver_version(version)
    touched: List[Path] = []
    for rel in ("frontend/package.json", "frontend/package-lock.json"):
        path = root / rel
        if _replace_json_top_version(path, sv):
            touched.append(path)
    return touched


def apply_version(
    target_version: str,
    *,
    root: Path = ROOT,
    sync_frontend: bool | None = None,
) -> List[Path]:
    """写入 VERSION；若为里程碑（patch==0）或显式指定，则同步前端 package 文件。"""
    major, minor, patch = parse_version(target_version)
    normalized = format_version(major, minor, patch)
    touched: List[Path] = [write_version_file(normalized, root=root)]

    should_sync = is_milestone(normalized) if sync_frontend is None else sync_frontend
    if should_sync:
        touched.extend(sync_frontend_packages(normalized, root=root))
    return touched


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="wikifxtg云控版本号管理工具")
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库根目录（默认自动定位）")
    parser.add_argument("--from-version", dest="from_version", help="指定递增起点版本（默认读 VERSION 文件）")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--show", action="store_true", help="输出当前 VERSION")
    group.add_argument("--next", action="store_true", help="按规则递增版本号并写回文件")
    group.add_argument("--print-next", action="store_true", help="仅打印下一个版本号，不写文件")
    group.add_argument("--set", dest="set_version", metavar="VER", help="手动设置指定版本号（如 0.7.0 或 0.8.0）")
    parser.add_argument(
        "--sync-frontend",
        action="store_true",
        default=None,
        help="强制同步 frontend/package.json 与 package-lock.json",
    )
    parser.add_argument(
        "--no-sync-frontend",
        dest="sync_frontend",
        action="store_false",
        help="即使遇到 *.0 里程碑也不改前端 package 文件",
    )
    parser.add_argument("--list-changed", action="store_true", help="逐行打印实际修改的相对路径（供 git hook 使用）")
    args = parser.parse_args(argv)

    root: Path = args.root.resolve()
    current = args.from_version.strip() if args.from_version else read_version_file(root)

    if args.show:
        print(current)
        return 0

    if args.print_next:
        print(next_version(current))
        return 0

    target = next_version(current) if args.next else args.set_version
    touched = apply_version(target, root=root, sync_frontend=args.sync_frontend)

    if args.list_changed:
        for p in touched:
            print(p.relative_to(root).as_posix())
    else:
        rel_list = ", ".join(p.relative_to(root).as_posix() for p in touched)
        print(f"{current} -> {read_version_file(root)} ({rel_list})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
