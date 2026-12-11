import { Command } from "commander";
import { compactObj, createClient, emit, parseCsv, parseJsonInput } from "../utils.js";

export function registerGroupCommands(program: Command): void {
  const groups = program.command("groups").description("账号分组管理");

  groups
    .command("list")
    .description("分组列表（GET /api/groups）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/groups"), cmd);
    });

  groups
    .command("create")
    .description("新建分组（POST /api/groups）")
    .requiredOption("-n, --name <name>", "分组名")
    .option("--description <desc>", "说明")
    .option("--color <hex>", "颜色标记")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        name: opts.name,
        ...(opts.description ? { description: opts.description } : {}),
        ...(opts.color ? { color: opts.color } : {}),
      });
      emit(await client.request("POST", "/api/groups", { body, dryRun: globals.dryRun }), cmd);
    });

  groups
    .command("update <groupId>")
    .description("修改分组（PATCH /api/groups/{id}）")
    .option("-n, --name <name>", "新名称")
    .option("--description <desc>", "新说明")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (groupId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.description !== undefined ? { description: opts.description } : {}),
      });
      emit(
        await client.request("PATCH", `/api/groups/${groupId}`, { body, dryRun: globals.dryRun }),
        cmd,
      );
    });

  groups
    .command("delete <groupId>")
    .description("删除分组（DELETE /api/groups/{id}）")
    .action(async (groupId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/groups/${groupId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  groups
    .command("add-accounts <groupId>")
    .description("将账号加入分组（POST /api/groups/{id}/accounts）")
    .requiredOption("--account-ids <ids>", "账号 ID（逗号分隔）")
    .action(async (groupId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/groups/${groupId}/accounts`, {
          body: { account_ids: parseCsv(opts.accountIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  groups
    .command("remove-accounts <groupId>")
    .description("将账号移出分组（POST /api/groups/{id}/accounts/remove）")
    .requiredOption("--account-ids <ids>", "账号 ID（逗号分隔）")
    .action(async (groupId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/groups/${groupId}/accounts/remove`, {
          body: { account_ids: parseCsv(opts.accountIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
