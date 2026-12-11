"""CLI 辅助端点：按需自省 OpenAPI Schema + 自托管 CLI 安装包下载。

为什么要挂在 `/api/cli/*`：
- 生产环境 Nginx 仅反代 `/api/`、`/health`、`/ready`，根路径 `/openapi.json` 会被 SPA 回退吃掉；
- 挂在 `/api/cli/schema` 既天然穿透 Nginx，又支持按 tag / 关键词 / HTTP 方法裁剪体积，
  避免一次向 AI 上下文吐出 279KB 全量 OpenAPI 文档。
"""

from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from app import __version__
from app.api.deps import get_current_user
from app.models import User

router = APIRouter(prefix="/cli", tags=["cli"])

_HTTP_METHODS = ("get", "post", "put", "patch", "delete")


def _collect_refs(node: Any, found: Set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
            found.add(ref.split("/")[-1])
        for value in node.values():
            _collect_refs(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_refs(item, found)


def _resolve_schemas(openapi: Dict[str, Any], seed_node: Any) -> Dict[str, Any]:
    all_schemas = (openapi.get("components") or {}).get("schemas") or {}
    wanted: Set[str] = set()
    queue: List[str] = []
    _collect_refs(seed_node, wanted)
    queue.extend(wanted)
    while queue:
        name = queue.pop()
        definition = all_schemas.get(name)
        if not definition:
            continue
        nested: Set[str] = set()
        _collect_refs(definition, nested)
        for child in nested:
            if child not in wanted:
                wanted.add(child)
                queue.append(child)
    return {name: all_schemas[name] for name in sorted(wanted) if name in all_schemas}


@router.get("/schema", summary="按模块/关键词查询后端 API Schema（供 tgcc schema 使用）")
async def cli_schema(
    request: Request,
    tag: Optional[str] = Query(default=None, description="按路由标签过滤，如 campaigns / accounts / group-intel"),
    q: Optional[str] = Query(default=None, description="按路径或中文摘要模糊搜索"),
    method: Optional[str] = Query(default=None, description="按 HTTP 方法过滤：GET / POST / PATCH / DELETE"),
    include_schema: bool = Query(default=False, description="是否附带请求参数与 Body JSON Schema（按需开启以省 Token）"),
    limit: int = Query(default=60, ge=1, le=200),
    _: User = Depends(get_current_user),
) -> Dict[str, Any]:
    openapi = request.app.openapi()
    paths = openapi.get("paths") or {}
    tag_filter = (tag or "").strip().lower()
    query_filter = (q or "").strip().lower()
    method_filter = (method or "").strip().lower()

    matched: List[Dict[str, Any]] = []
    all_tags: Set[str] = set()

    for path, path_item in sorted(paths.items()):
        if not path.startswith("/api/"):
            continue
        if path.startswith("/api/webhook/"):
            continue
        for http_method in _HTTP_METHODS:
            op = path_item.get(http_method)
            if not isinstance(op, dict):
                continue
            tags = [str(item) for item in (op.get("tags") or [])]
            for item in tags:
                all_tags.add(item)
            summary = str(op.get("summary") or "")
            description = str(op.get("description") or "")

            if method_filter and http_method != method_filter:
                continue
            if tag_filter and not any(t.lower() == tag_filter for t in tags):
                continue
            if query_filter:
                haystack = f"{path} {summary} {description} {' '.join(tags)}".lower()
                if query_filter not in haystack:
                    continue

            entry: Dict[str, Any] = {
                "method": http_method.upper(),
                "path": path,
                "tags": tags,
                "summary": summary,
            }
            if include_schema:
                params = op.get("parameters") or []
                req_body = op.get("requestBody")
                if params:
                    entry["parameters"] = params
                if req_body:
                    entry["request_body"] = req_body
                if description:
                    entry["description"] = description
            matched.append(entry)

    total = len(matched)
    sliced = matched[:limit]
    result: Dict[str, Any] = {
        "version": __version__,
        "total": total,
        "returned": len(sliced),
        "truncated": total > len(sliced),
        "available_tags": sorted(all_tags),
        "endpoints": sliced,
    }
    if include_schema:
        result["schemas"] = _resolve_schemas(openapi, sliced)
    return result


def _locate_cli_tarball() -> Optional[pathlib.Path]:
    """寻找预先打包好的 tgcc-cli.tgz（兼容宿主机仓库与 Docker 容器布局）。"""
    here = pathlib.Path(__file__).resolve()
    candidates: List[pathlib.Path] = []
    if len(here.parents) > 4:
        candidates.append(here.parents[4] / "cli" / "dist-pack" / "tgcc-cli.tgz")
    candidates.append(pathlib.Path("/app/cli-pack/tgcc-cli.tgz"))
    for path in candidates:
        if path.is_file():
            return path
    return None


@router.get("/package.tgz", summary="下载自托管 tgcc-cli 安装包（供 npm install -g 直接安装）")
async def download_cli_package() -> FileResponse:
    """不要求鉴权：`npm install -g <url>` 不会带 Bearer 头，且 CLI 包只含客户端壳代码不含任何密钥。"""
    tarball = _locate_cli_tarball()
    if tarball is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="尚未构建 CLI 安装包，请在仓库根目录执行 scripts/build_cli_pack.sh 生成 cli/dist-pack/tgcc-cli.tgz",
        )
    return FileResponse(
        tarball,
        media_type="application/gzip",
        filename="tgcc-cli.tgz",
    )


@router.head("/package.tgz", include_in_schema=False)
async def head_cli_package() -> FileResponse:
    return await download_cli_package()
