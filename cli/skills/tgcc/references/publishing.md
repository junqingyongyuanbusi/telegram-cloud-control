# 发布排期与素材运营（Publishing Playbook）

## 标准发布排期 SOP

### 1. 检查号池与素材池
```bash
tgcc accounts:summary
tgcc materials:pools
```

### 2. 准备素材（文字或本地媒体）
- 新建文字素材（同名自动进入同一轮发池，发送时每个账号/群随机抽一条）：
  ```bash
  tgcc materials:create --name "promo-1215" --text "活动文案内容..."
  ```
- 上传本地图片 / 视频 / 文件（最大 20MB）：
  ```bash
  tgcc upload ./banner.png --name "promo-1215" --caption "配文内容..."
  ```
- 批量粘贴导入文字素材：
  ```bash
  tgcc materials:import --file ./materials.txt
  ```

### 3. 挑选目标群并预检覆盖率
- 按语言 / 国家 / 人数 / 可发言筛群（务必查 `profiles`，不要只查 `library`）：
  ```bash
  tgcc group-intel:profiles --lang vi --speakable --min-members 500 --page-size 30 --fields id,title,username,member_count,language,can_send
  ```
- 或查看账号已入的可群发群：
  ```bash
  tgcc campaigns:group-options --limit 50
  ```
- 预检覆盖率（看每个群有几个在群可发言账号）：
  ```bash
  tgcc campaigns:coverage --scope all --targets "@group1,@group2"
  ```

### 4. 立即发布 vs 定时排期
- **素材群发（立即执行）**：
  ```bash
  tgcc campaigns:material-send \
    --scope all \
    --dispatch round_robin \
    --material-name "promo-1215" \
    --targets "@group1,@group2" \
    --send-window "09:00-22:00"
  ```
- **批量群发（文本/可选附带素材）**：
  ```bash
  tgcc campaigns:group-broadcast --scope all --target-groups "@group1,@group2" --text "公告内容"
  ```
- **批量私信**：
  ```bash
  tgcc campaigns:bulk-pm --scope all --targets "@user1,@user2" --text "你好..."
  ```
- **加群并群发流水线**：
  ```bash
  tgcc campaigns:join-and-send --scope all --targets "https://t.me/+xxx,@public_group" --text "大家好"
  ```
- **一次性定时发布（如“下周二 10:00 发一次”）**：
  ```bash
  tgcc schedules:create \
    --name "越南群周二活动" \
    --action material_send \
    --repeat once \
    --run-at "2026-12-15T10:00:00+08:00" \
    --send-window "09:00-22:00" \
    --payload '{"scope":"all","dispatch":"round_robin","material_name":"promo-1215","targets":["@group1","@group2"]}'
  ```
- **每天定点发布（连发 7 天）**：
  ```bash
  tgcc schedules:create \
    --name "每日早报" \
    --action material_send \
    --repeat daily \
    --daily-time "10:00" \
    --total-runs 7 \
    --payload '{"scope":"all","material_name":"daily-news","targets":["@group1"]}'
  ```
- 定时计划管理：`tgcc schedules:list`、`tgcc schedules:enable <id>`、`tgcc schedules:disable <id>`、`tgcc schedules:run-now <id>`、`tgcc schedules:delete <id>`。

### 5. 监控批次与复盘
```bash
tgcc campaigns:batches --limit 10
tgcc campaigns:batch <batch_id>
tgcc tasks:watch --batch <batch_id> --max-wait 300
tgcc campaigns:my-summary                    # 个人/操作员可用
tgcc campaigns:daily-summary-preview         # 管理员全站汇总
tgcc campaigns:batch-cancel <batch_id>       # 紧急中止批次
```
