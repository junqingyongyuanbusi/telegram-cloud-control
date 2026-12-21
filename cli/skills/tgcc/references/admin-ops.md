# 任务排障、导出、管理与通用元命令（Admin & Ops Playbook）

## 任务队列与排障
```bash
tgcc tasks:list --only-failed --page-size 20
tgcc tasks:get <task_id>
tgcc tasks:logs <task_id>
tgcc tasks:retry <task_id>
tgcc tasks:bulk-retry --task-ids "<id1>,<id2>"
tgcc tasks:cancel <task_id>
tgcc tasks:watch --task-id <task_id> --max-wait 180
```

## CSV 报表导出
```bash
tgcc export:accounts -o ./accounts.csv
tgcc export:tasks --param only_failed=true -o ./failed_tasks.csv
tgcc export:messages -q "关键词" -o ./messages.csv
tgcc export:dialogs -o ./dialogs.csv
tgcc export:audit -o ./audit.csv
# 群档案全量或按条件导出 CSV（等价于 tgcc group-intel:export-profiles）
tgcc export:group-profiles -o ./group_profiles.csv
tgcc export:group-profiles -q "forex" --kind megagroup --lang en --speakable -o ./forex_groups.csv
# 私信记录 / 对方 @username + 账号 ID 导出（等价于 tgcc dialogs:export-private）
tgcc export:private-chats --preview
tgcc export:private-chats --mode contacts -o ./private_contacts.csv
tgcc export:private-chats --mode messages --dialog-ids "<id1>,<id2>" --from 2026-12-01T00:00:00Z -o ./private_messages.csv
tgcc export:private-chats --mode zip --only-with-username -o ./private_chats.zip
tgcc dialogs:sync-batch --dialog-ids "<id1>,<id2>" --limit 100
```

## 审计、通知、员工与分配
```bash
tgcc audit:list --page-size 20
tgcc notifications:list
tgcc notifications:read-all
tgcc users:list
tgcc assignments:list
tgcc browser:status
```

## 全站兜底：动态查 Schema 与通用 API 直调
当不确定某个复杂请求体字段，或后端刚新增了接口时：
```bash
# 按模块或关键词查精确请求体 Schema
tgcc schema --tag campaigns --detail
tgcc schema "reply-rules" --detail

# 通用直调任意接口（支持 JSON Body、@file.json、multipart -F、下载 -o）
tgcc api GET /api/dashboard
tgcc api POST /api/group-intel/keyword-watches -d '{"keyword":"VIP","enabled":true}'
```
