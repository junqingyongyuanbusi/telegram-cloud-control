---
name: tgcc
description: Operate the wikifxtg云控 Telegram cloud-control platform via the `tgcc` CLI (materials upload, target group search, coverage check, broadcast/PM/scheduled publishing, account matrix operations, group intelligence, dialogs/relays, tasks monitoring, and CSV/ZIP exports). Use whenever the user asks to schedule or send Telegram campaigns, upload materials, query accounts/groups/tasks, or automate any wikifxtg云控 backend operation.
---

# wikifxtg云控 CLI (`tgcc`) 操作手册

你可以通过命令行工具 `tgcc` 全面操作 `wikifxtg云控`（默认地址 `https://tgcc.nexory.top`，也可通过 `TGCC_API_URL` / `--url` 覆盖）。命令同时支持空格写法（`tgcc schedules create`）与冒号写法（`tgcc schedules:create`），管道/非终端模式下默认输出标准 JSON。

## 硬性执行规则

1. **先验身份再动手**：每次新会话首次操作前执行 `tgcc auth:status` 确认已连接目标环境、账号角色与可见号池数量；若返回退出码 `3`，提示用户在控制台顶栏「AI 助手 / API 密钥」弹窗复制 `TGCC_API_KEY` 或执行 `tgcc auth:login`。
2. **媒体素材必须先上传再发布**：绝不把本地图片/视频路径直接拼进群发或定时计划参数。先执行 `tgcc upload ./path/to/file.png --name "<池名>" --caption "<配文>"`（或 `tgcc materials:upload`）获取 `id` / `name`，再传入发布命令。
3. **群发前先预检**：执行 `campaigns:material-send`、`campaigns:group-broadcast` 或新建定时计划前，优先查号池概览（`tgcc accounts:summary`）、确认素材池（`tgcc materials:pools`）并跑覆盖率预检（`tgcc campaigns:coverage`），向用户简述匹配号数、目标群与节奏。
4. **控制上下文体积**：查列表优先用 `--page-size 20` 与 `--fields id,name,status` 裁剪字段，避免一次性拉取上百条大对象撑爆上下文。
5. **不确定的接口先查 Schema**：不要瞎猜字段名。用 `tgcc schema <关键词> --detail` 直接查看线上实时 OpenAPI 参数定义；若是新增未封装接口，可用 `tgcc api <METHOD> <PATH> -d '{...}'` 直接调用。
6. **高危不可逆操作前确认意图**：除非用户明确要求，不要擅自执行 `accounts:delete`、`accounts:bulk:delete`、`users:delete`、`materials:delete`。

## 模块按需参考（Progressive Disclosure）

按当前任务类型，**只读取对应模块参考文件**：

- **安排发布、素材上传、定时排期与复盘** → [references/publishing.md](references/publishing.md)
- **号池巡检、批量运维、导入账号与登录** → [references/accounts.md](references/accounts.md)
- **精准找群、群档案筛选、采集、关键词监听与自动回复** → [references/group-intel.md](references/group-intel.md)
- **客服收件箱、会话消息、AI 草稿、官方 Bot 与转发** → [references/dialogs-relays.md](references/dialogs-relays.md)
- **任务队列排障、CSV/ZIP 导出、员工分配、审计与 `schema`/`api` 兜底** → [references/admin-ops.md](references/admin-ops.md)

## 退出码速查

- `0`：成功
- `2`：参数/JSON 格式错误（检查字段或跑 `tgcc schema ... --detail`）
- `3`：鉴权失败或角色权限不足（401/403）
- `4`：资源不存在（404）
- `5`：服务端错误或网络超时
