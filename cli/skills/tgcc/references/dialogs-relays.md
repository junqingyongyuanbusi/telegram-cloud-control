# 会话、收件箱、AI 草稿与 Bot 中继（Dialogs & Relays Playbook）

## 客服收件箱与会话消息
```bash
tgcc dialogs:inbox --page-size 20
tgcc dialogs:list --kind private --page-size 20
tgcc dialogs:messages <dialog_id> --page-size 50
tgcc dialogs:sync <dialog_id>
tgcc dialogs:read <dialog_id>
```

## AI 草稿与消息收发
```bash
tgcc dialogs:draft-create <dialog_id> --prompt "礼貌跟进开户进度"
tgcc dialogs:drafts <dialog_id>
tgcc messages:send --dialog-id <dialog_id> --text "您好，这边为您安排..."
tgcc messages:search -q "代理" --page-size 20
```

## 官方 Bot 与转发规则（多为管理员权限）
```bash
tgcc bots:list
tgcc bots:check <bot_id>
tgcc relays:list
tgcc relays:links
tgcc relays:bot-broadcast --bot-id <bot_id> --targets "-100123456" --text "系统通知"
```
