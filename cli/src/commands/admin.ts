import { Command } from "commander";
import { compactObj, createClient, emit, parseBool, parseCsv, parseJsonInput, parseNumber } from "../utils.js";

export function registerAdminCommands(program: Command): void {
  const users = program.command("users").description("员工账号管理（需管理员）");

  users
    .command("list")
    .description("员工列表（GET /api/users）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/users"), cmd);
    });

  users
    .command("create")
    .description("新建员工（POST /api/users）")
    .option("-u, --username <username>", "用户名")
    .option("-p, --password <password>", "密码")
    .option("--display-name <name>", "显示名")
    .option("--role <role>", "admin | operator", "operator")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.username ? { username: opts.username } : {}),
        ...(opts.password ? { password: opts.password } : {}),
        ...(opts.displayName ? { display_name: opts.displayName } : {}),
        ...(opts.role ? { role: opts.role } : {}),
      });
      emit(await client.request("POST", "/api/users", { body, dryRun: globals.dryRun }), cmd);
    });

  users
    .command("update <userId>")
    .description("修改员工（PATCH /api/users/{id}）")
    .option("--display-name <name>", "显示名")
    .option("--role <role>", "admin | operator")
    .option("--active <bool>", "是否启用（true/false）")
    .option("--password <pwd>", "重置密码")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (userId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.displayName ? { display_name: opts.displayName } : {}),
        ...(opts.role ? { role: opts.role } : {}),
        ...(opts.active !== undefined ? { is_active: parseBool(opts.active) } : {}),
        ...(opts.password ? { password: opts.password } : {}),
      });
      emit(
        await client.request("PATCH", `/api/users/${userId}`, { body, dryRun: globals.dryRun }),
        cmd,
      );
    });

  users
    .command("delete <userId>")
    .description("删除员工（DELETE /api/users/{id}）")
    .action(async (userId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/users/${userId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  const assignments = program.command("assignments").description("员工账号分配（需管理员）");

  assignments
    .command("list")
    .description("查看分配总览（GET /api/assignments）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/assignments"), cmd);
    });

  assignments
    .command("assign")
    .description("将账号分配给员工（POST /api/assignments）")
    .requiredOption("--user-id <id>", "员工 ID")
    .requiredOption("--account-ids <ids>", "账号 ID（逗号分隔）")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/assignments", {
          body: { user_id: opts.userId, account_ids: parseCsv(opts.accountIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  assignments
    .command("unassign")
    .description("取消员工账号分配（DELETE /api/assignments）")
    .requiredOption("--user-id <id>", "员工 ID")
    .requiredOption("--account-ids <ids>", "账号 ID（逗号分隔）")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", "/api/assignments", {
          body: { user_id: opts.userId, account_ids: parseCsv(opts.accountIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  const audit = program.command("audit").description("操作审计记录");

  audit
    .command("list")
    .description("审计日志列表（GET /api/audit）")
    .option("--action <action>", "按动作筛选")
    .option("--user-id <id>", "按用户筛选")
    .option("--account-id <id>", "按账号筛选")
    .option("-q, --query <q>", "关键词")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/audit", {
          query: compactObj({
            action: opts.action,
            user_id: opts.userId,
            account_id: opts.accountId,
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  const notifications = program.command("notifications").description("通知流（铃铛）");

  notifications
    .command("list")
    .description("通知列表（GET /api/notifications）")
    .option("--limit <n>", "条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/notifications", {
          query: compactObj({ limit: parseNumber(opts.limit) }),
        }),
        cmd,
      );
    });

  notifications
    .command("read <notificationId>")
    .description("标记单条已读（POST /api/notifications/{id}/read）")
    .action(async (notificationId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/notifications/${notificationId}/read`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  notifications
    .command("read-all")
    .description("全部标记已读（POST /api/notifications/read-all）")
    .action(async (_opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/notifications/read-all", { dryRun: globals.dryRun }),
        cmd,
      );
    });

  const browser = program.command("browser").description("内置浏览器辅助（入群人机验证环境）");

  browser
    .command("status")
    .description("浏览器环境自检（GET /api/browser/status）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/browser/status"), cmd);
    });

  browser
    .command("solve")
    .description("执行网页验证（POST /api/browser/solve）")
    .option("--target-url <targetUrl>", "验证页 URL")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.targetUrl ? { url: opts.targetUrl } : {}),
      });
      emit(await client.request("POST", "/api/browser/solve", { body, dryRun: globals.dryRun }), cmd);
    });
}
