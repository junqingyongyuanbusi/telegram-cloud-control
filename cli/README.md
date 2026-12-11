# `tgcc-cli` —— wikifxtg云控全功能 Node.js CLI & AI Agent Skills

面向终端用户与 AI 助手（Claude Code、Codex CLI、Cursor、Antigravity、OpenClaw 等）的全功能命令行工具，覆盖 `wikifxtg云控` 全部 20+ 业务模块与 170+ API。

## 安装（无需公共 npm）

### 方式 A：自托管安装包一键安装（推荐）
```bash
npm install -g https://tgcc.nexory.top/api/cli/package.tgz
```

### 方式 B：本地源码安装
```bash
cd cli && npm install && npm run build && npm link
```

## 配置 API Key（控制台顶栏「AI 助手 / API 密钥」弹窗获取）

```bash
# 方式 1：环境变量（适合 CI / 远程服务器 / 临时会话）
export TGCC_API_URL="https://tgcc.nexory.top"
export TGCC_API_KEY="tgcc_xxxxxxxxxxxxxxxxxxxxxxxx"

# 方式 2：持久化写入 ~/.tgcc/config.json（权限 0600，适合本机长期使用）
tgcc auth:login --url https://tgcc.nexory.top --key "$TGCC_API_KEY"
tgcc auth:status
```

## 为 AI 助手安装内置 Skill

```bash
tgcc skill:install
```
默认同时安装到 `~/.agents/skills/tgcc` 与 `~/.claude/skills/tgcc`（可用 `--target agents|claude|cursor|all` 指定）。

## 常用命令示例

```bash
tgcc dashboard
tgcc accounts:summary
tgcc upload ./banner.png --name "promo-1215" --caption "活动配文"
tgcc group-intel:profiles --lang vi --speakable --min-members 500
tgcc campaigns:coverage --scope all --targets "@g1,@g2"
tgcc schedules:create --name "周二发布" --action material_send --repeat once --run-at "2026-12-15T10:00:00+08:00" --payload '{"scope":"all","material_name":"promo-1215","targets":["@g1","@g2"]}'
tgcc schema campaigns --detail
tgcc api GET /api/dashboard
```
