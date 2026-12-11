# 号池、分组、代理与批量运维（Accounts Playbook）

## 号池查询与体检
```bash
tgcc accounts:summary
tgcc accounts:list --status healthy --page-size 20 --fields id,phone_masked,username,status,group_name
tgcc accounts:overview <account_id>
tgcc accounts:matrix <account_id>
```

## 批量运维（支持 `--all` / `--group-id <id>` / `--account-ids id1,id2`）
```bash
tgcc accounts:bulk:check --all
tgcc accounts:bulk:probe --group-id <group_id>        # 深度验活
tgcc accounts:bulk:warmup --group-id <group_id>       # 官方养号
tgcc accounts:bulk:sync-dialogs --all                 # 同步群/会话列表
tgcc accounts:bulk:throttle --all --clear-flood true  # 解熔断/改节流
tgcc accounts:bulk:appeal --account-ids <id1,id2>     # @SpamBot 申诉
tgcc accounts:bulk:group --account-ids <id1> --target-group-id <group_id>
tgcc accounts:bulk:proxy --account-ids <id1> --proxy-id <proxy_id>
```

## 账号导入（先预览再导入）
```bash
tgcc accounts:import:formats
tgcc accounts:import:parse ./tdata_pack.zip --kind tdata
tgcc accounts:import:run ./tdata_pack.zip --kind tdata --group-id <group_id> --proxy-id <proxy_id>
tgcc accounts:import:batches
```

## 分组与代理管理
```bash
tgcc groups:list
tgcc groups:create --name "越南号池"
tgcc proxies:list
tgcc proxies:create --name "SG-01" --scheme socks5 --host 1.2.3.4 --port 1080
tgcc proxies:bind-accounts <proxy_id> --account-ids <id1,id2>
```
