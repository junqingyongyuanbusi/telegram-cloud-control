import { Command } from "commander";
import {
  buildScopePayload,
  compactObj,
  createClient,
  emit,
  parseBool,
  parseJsonInput,
  parseNumber,
} from "../utils.js";

function withBulkScope(cmd: Command): Command {
  return cmd
    .option("--scope <scope>", "账号范围：all 或 group:<分组ID>")
    .option("--all", "全部可见账号")
    .option("--group-id <id>", "按分组 ID 选择")
    .option("--account-ids <ids>", "指定账号 ID（逗号分隔）")
    .option("-d, --data <json>", "原始 JSON 或 @file.json");
}

export function registerAccountBulkCommands(accounts: Command): void {
  const bulk = accounts.command("bulk").description("账号批量运维（检测 / 验活 / 养号 / 申诉 / 改组 / 改代理等）");

  const simpleBulkEndpoints: Array<[string, string, string]> = [
    ["check", "/api/accounts/bulk/check", "批量检测"],
    ["sync-dialogs", "/api/accounts/bulk/sync-dialogs", "批量同步会话"],
    ["disable", "/api/accounts/bulk/disable", "批量停用"],
    ["enable", "/api/accounts/bulk/enable", "批量启用"],
    ["release-lease", "/api/accounts/bulk/release-lease", "批量释放租约"],
    ["probe", "/api/accounts/bulk/probe", "批量深度验活"],
    ["warmup", "/api/accounts/bulk/warmup", "批量官方养号"],
    ["appeal", "/api/accounts/bulk/appeal", "批量 @SpamBot 申诉解封"],
    ["delete", "/api/accounts/bulk/delete", "批量删除账号（不可恢复）"],
  ];

  for (const [name, endpoint, desc] of simpleBulkEndpoints) {
    withBulkScope(bulk.command(name).description(`${desc}（POST ${endpoint}）`)).action(
      async (opts, cmd) => {
        const { client, globals } = createClient(cmd);
        const body = { ...buildScopePayload(opts), ...parseJsonInput(opts.data) };
        emit(await client.request("POST", endpoint, { body, dryRun: globals.dryRun }), cmd);
      },
    );
  }

  withBulkScope(
    bulk
      .command("status")
      .description("批量改启用状态（POST /api/accounts/bulk/status）")
      .option("--target-status <status>", "目标状态"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...parseJsonInput(opts.data),
      ...(opts.targetStatus ? { status: opts.targetStatus } : {}),
    });
    emit(
      await client.request("POST", "/api/accounts/bulk/status", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  withBulkScope(
    bulk
      .command("assign")
      .description("批量分配 / 取消分配给员工（仅 admin，POST /api/accounts/bulk/assign）")
      .option("--user-id <id>", "员工 ID")
      .option("--unassign", "取消分配"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...parseJsonInput(opts.data),
      ...(opts.userId ? { user_id: opts.userId } : {}),
      ...(opts.unassign ? { action: "unassign" } : {}),
    });
    emit(
      await client.request("POST", "/api/accounts/bulk/assign", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  withBulkScope(
    bulk
      .command("group")
      .description("批量改分组（POST /api/accounts/bulk/group）")
      .option("--target-group-id <id>", "目标分组 ID（传 null 移出分组）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const targetGroupId =
      opts.targetGroupId === "null" ? null : (opts.targetGroupId as string | undefined);
    const body = {
      ...buildScopePayload(opts),
      ...parseJsonInput(opts.data),
      ...(opts.targetGroupId !== undefined ? { group_id: targetGroupId } : {}),
    };
    emit(
      await client.request("POST", "/api/accounts/bulk/group", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  withBulkScope(
    bulk
      .command("proxy")
      .description("批量改代理（POST /api/accounts/bulk/proxy）")
      .option("--proxy-id <id>", "代理 ID（传 null 改为直连）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const proxyId = opts.proxyId === "null" ? null : (opts.proxyId as string | undefined);
    const body = {
      ...buildScopePayload(opts),
      ...parseJsonInput(opts.data),
      ...(opts.proxyId !== undefined ? { proxy_id: proxyId } : {}),
    };
    emit(
      await client.request("POST", "/api/accounts/bulk/proxy", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  withBulkScope(
    bulk
      .command("throttle")
      .description("批量设置节流参数 / 解熔断（POST /api/accounts/bulk/throttle）")
      .option("--daily-limit <n>", "每日上限")
      .option("--min-interval <sec>", "最小动作间隔秒")
      .option("--clear-flood <bool>", "解除 FloodWait 熔断（true/false）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...parseJsonInput(opts.data),
      ...(opts.dailyLimit !== undefined
        ? { daily_message_limit: parseNumber(opts.dailyLimit) }
        : {}),
      ...(opts.minInterval !== undefined
        ? { min_action_interval: parseNumber(opts.minInterval) }
        : {}),
      ...(opts.clearFlood !== undefined ? { clear_flood: parseBool(opts.clearFlood) } : {}),
    });
    emit(
      await client.request("POST", "/api/accounts/bulk/throttle", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });
}
