# 群情报、找群与监听规则（Group Intel Playbook）

## 1. 检索已有群资源
```bash
tgcc group-intel:stats
tgcc group-intel:profiles --lang vi --speakable --min-members 300 --page-size 30
tgcc group-intel:search-local -q "forex" --limit 30
tgcc group-intel:profile <profile_id>
tgcc group-intel:members <profile_id> --page-size 50
```

## 2. 精准找群与入库
```bash
# 不确定完整字段时可先看 Schema：tgcc schema "search/precise" --detail
tgcc group-intel:search-precise --all --keywords "forex,trading"
tgcc group-intel:search-batch <batch_id>
tgcc group-intel:search-matches <task_id>
tgcc group-intel:match-save <match_id>
```

## 3. 批量体检 / 采集群情报
```bash
tgcc group-intel:inspect --all --targets "https://t.me/group1,https://t.me/group2"
tgcc group-intel:collect --all --targets "@group1,@group2"
tgcc group-intel:collect-link --all --targets "https://t.me/+invite"
tgcc group-intel:jobs
```

## 4. 关键词监听、自动回复与数据导出
```bash
tgcc group-intel:watches:list
tgcc group-intel:hits --page-size 20
tgcc group-intel:reply-rules:list
tgcc group-intel:export-members --profile-id <id> -o ./members.csv
tgcc group-intel:export-zip -o ./group_intel.zip
```
