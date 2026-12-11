import { Command } from "commander";
import { attachFileToForm } from "../client.js";
import {
  buildScopePayload,
  compactObj,
  createClient,
  emit,
  parseCsv,
  parseJsonInput,
  parseNumber,
} from "../utils.js";
import { registerAccountBulkCommands } from "./accountsBulk.js";
import { registerAccountImportAndLoginCommands } from "./accountsImport.js";

export function registerAccountCommands(program: Command): void {
  const accounts = program.command("accounts").description("账号池管理、批量运维、导入与登录");

  accounts
    .command("list")
    .description("账号列表（GET /api/accounts）")
    .option("--status <status>", "状态过滤（healthy / banned / limited 等）")
    .option("--group-id <id>", "分组 ID")
    .option("--proxy-id <id>", "代理 ID")
    .option("-q, --query <q>", "模糊搜索手机号/用户名/备注")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .option("--sort <field>", "排序字段")
    .option("--order <dir>", "asc | desc")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/accounts", {
          query: compactObj({
            status: opts.status,
            group_id: opts.groupId,
            proxy_id: opts.proxyId,
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
            sort: opts.sort,
            order: opts.order,
          }),
        }),
        cmd,
      );
    });

  accounts
    .command("summary")
    .description("账号汇总统计（GET /api/accounts/summary）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/accounts/summary"), cmd);
    });

  accounts
    .command("get <accountId>")
    .description("账号详情（GET /api/accounts/{id}）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/${accountId}`), cmd);
    });

  accounts
    .command("overview <accountId>")
    .description("账号详情聚合视图（GET /api/accounts/{id}/overview）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/${accountId}/overview`), cmd);
    });

  accounts
    .command("matrix <accountId>")
    .description("账号矩阵状态：健康分 / 节流 / 设备指纹（GET /api/accounts/{id}/matrix）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/${accountId}/matrix`), cmd);
    });

  accounts
    .command("create")
    .description("账号建档（POST /api/accounts）")
    .option("--phone <phone>", "手机号")
    .option("--display-name <name>", "显示名")
    .option("--group-id <id>", "分组 ID")
    .option("--proxy-id <id>", "代理 ID")
    .option("--remark <text>", "备注")
    .option("-d, --data <json>", "原始 JSON 或 @file.json")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data);
      const body = compactObj({
        ...base,
        ...(opts.phone ? { phone: opts.phone } : {}),
        ...(opts.displayName ? { display_name: opts.displayName } : {}),
        ...(opts.groupId ? { group_id: opts.groupId } : {}),
        ...(opts.proxyId ? { proxy_id: opts.proxyId } : {}),
        ...(opts.remark ? { remark: opts.remark } : {}),
      });
      emit(await client.request("POST", "/api/accounts", { body, dryRun: globals.dryRun }), cmd);
    });

  accounts
    .command("update <accountId>")
    .description("修改账号（PATCH /api/accounts/{id}）")
    .option("--display-name <name>", "显示名")
    .option("--group-id <id>", "分组 ID")
    .option("--proxy-id <id>", "代理 ID")
    .option("--remark <text>", "备注")
    .option("--status <status>", "状态")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (accountId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data);
      const body = compactObj({
        ...base,
        ...(opts.displayName ? { display_name: opts.displayName } : {}),
        ...(opts.groupId ? { group_id: opts.groupId } : {}),
        ...(opts.proxyId ? { proxy_id: opts.proxyId } : {}),
        ...(opts.remark !== undefined ? { remark: opts.remark } : {}),
        ...(opts.status ? { status: opts.status } : {}),
      });
      emit(
        await client.request("PATCH", `/api/accounts/${accountId}`, {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("enable <accountId>")
    .description("启用账号（POST /api/accounts/{id}/enable）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/${accountId}/enable`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("disable <accountId>")
    .description("停用账号并释放租约（POST /api/accounts/{id}/disable）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/${accountId}/disable`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("delete <accountId>")
    .description("删除账号（DELETE /api/accounts/{id}）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/accounts/${accountId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  accounts
    .command("release-lease <accountId>")
    .description("释放单号租约（POST /api/accounts/{id}/release-lease）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/${accountId}/release-lease`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("sync-dialogs <accountId>")
    .description("同步单号会话列表（POST /api/accounts/{id}/sync-dialogs）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/${accountId}/sync-dialogs`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("check <accountId>")
    .description("单号检测（POST /api/accounts/{id}/check）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/${accountId}/check`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("check-batch")
    .description("批量检测（POST /api/accounts/check）")
    .option("--scope <scope>", "范围：all 或 group:<ID>")
    .option("--all", "全部账号")
    .option("--group-id <id>", "按分组")
    .option("--account-ids <ids>", "指定账号 ID（逗号分隔）")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = { ...buildScopePayload(opts), ...parseJsonInput(opts.data) };
      emit(await client.request("POST", "/api/accounts/check", { body, dryRun: globals.dryRun }), cmd);
    });

  accounts
    .command("profile <accountId>")
    .description("修改账号资料/头像（POST /api/accounts/{id}/profile）")
    .option("--first-name <name>", "名")
    .option("--last-name <name>", "姓")
    .option("--about <bio>", "简介")
    .option("--avatar <file>", "头像图片文件路径")
    .option("-d, --data <json>", "原始 JSON（无头像文件时）")
    .action(async (accountId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      if (opts.avatar) {
        const form = new FormData();
        attachFileToForm(form, "avatar", opts.avatar);
        if (opts.firstName) form.append("first_name", opts.firstName);
        if (opts.lastName) form.append("last_name", opts.lastName);
        if (opts.about) form.append("about", opts.about);
        emit(
          await client.request("POST", `/api/accounts/${accountId}/profile`, {
            form,
            dryRun: globals.dryRun,
          }),
          cmd,
        );
        return;
      }
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.firstName ? { first_name: opts.firstName } : {}),
        ...(opts.lastName ? { last_name: opts.lastName } : {}),
        ...(opts.about ? { about: opts.about } : {}),
      });
      emit(
        await client.request("POST", `/api/accounts/${accountId}/profile`, {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  accounts
    .command("avatar <accountId>")
    .description("下载账号缓存头像（GET /api/accounts/{id}/avatar）")
    .option("-o, --output <file>", "保存路径")
    .action(async (accountId: string, opts, cmd) => {
      const { client } = createClient(cmd);
      const res = await client.download(`/api/accounts/${accountId}/avatar`, {
        outFile: opts.output || `./avatar_${accountId.slice(0, 8)}.jpg`,
      });
      if (opts.output !== "-") emit(res, cmd);
    });

  registerAccountBulkCommands(accounts);
  registerAccountImportAndLoginCommands(accounts);
}
