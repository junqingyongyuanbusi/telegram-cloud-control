import { Command } from "commander";
import { attachFileToForm } from "../client.js";
import { compactObj, createClient, emit, parseJsonInput, parseNumber } from "../utils.js";

export function registerAccountImportAndLoginCommands(accounts: Command): void {
  const imp = accounts.command("import").description("账号批量导入（Session 串 / .session / tdata.zip）");

  imp
    .command("formats")
    .description("查看支持的导入格式（GET /api/accounts/import/formats）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/accounts/import/formats"), cmd);
    });

  imp
    .command("parse [files...]")
    .description("解析预览不写库（POST /api/accounts/import/parse）")
    .option("--kind <kind>", "auto | session_string | session_file | tdata | phone", "auto")
    .option("--text <text>", "直接粘贴文本内容")
    .action(async (files: string[], opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const form = new FormData();
      form.append("kind", opts.kind || "auto");
      if (opts.text) form.append("text", opts.text);
      for (const f of files || []) {
        attachFileToForm(form, "files", f);
      }
      emit(
        await client.request("POST", "/api/accounts/import/parse", {
          form,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  imp
    .command("run [files...]")
    .description("正式导入账号（POST /api/accounts/import）")
    .option("--kind <kind>", "auto | session_string | session_file | tdata | phone", "auto")
    .option("--text <text>", "直接粘贴文本内容")
    .option("--group-id <id>", "绑定分组 ID")
    .option("--proxy-id <id>", "绑定代理 ID")
    .option("--source-name <name>", "导入来源备注")
    .action(async (files: string[], opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const form = new FormData();
      form.append("kind", opts.kind || "auto");
      if (opts.text) form.append("text", opts.text);
      if (opts.groupId) form.append("group_id", opts.groupId);
      if (opts.proxyId) form.append("proxy_id", opts.proxyId);
      if (opts.sourceName) form.append("source_name", opts.sourceName);
      for (const f of files || []) {
        attachFileToForm(form, "files", f);
      }
      emit(
        await client.request("POST", "/api/accounts/import", {
          form,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  imp
    .command("batches")
    .description("导入批次列表（GET /api/accounts/import/batches）")
    .option("--limit <n>", "条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/accounts/import/batches", {
          query: compactObj({ limit: parseNumber(opts.limit) }),
        }),
        cmd,
      );
    });

  imp
    .command("batch <batchId>")
    .description("导入批次详情（GET /api/accounts/import/batches/{id}）")
    .action(async (batchId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/import/batches/${batchId}`), cmd);
    });

  const login = accounts.command("login").description("Telegram 账号验证码 / 扫码登录流程");

  login
    .command("start")
    .description("发起验证码登录（POST /api/accounts/login/start）")
    .option("--account-id <id>", "账号 ID")
    .option("--phone <phone>", "手机号")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.accountId ? { account_id: opts.accountId } : {}),
        ...(opts.phone ? { phone: opts.phone } : {}),
      });
      emit(
        await client.request("POST", "/api/accounts/login/start", { body, dryRun: globals.dryRun }),
        cmd,
      );
    });

  login
    .command("state <accountId>")
    .description("查询验证码登录进度（GET /api/accounts/login/state/{id}）")
    .action(async (accountId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/login/state/${accountId}`), cmd);
    });

  login
    .command("code")
    .description("提交登录验证码（POST /api/accounts/login/code）")
    .requiredOption("--account-id <id>", "账号 ID")
    .requiredOption("--code <code>", "验证码")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/accounts/login/code", {
          body: { account_id: opts.accountId, code: opts.code },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  login
    .command("password")
    .description("提交两步验证密码（POST /api/accounts/login/password）")
    .requiredOption("--account-id <id>", "账号 ID")
    .requiredOption("--password <pwd>", "两步密码")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/accounts/login/password", {
          body: { account_id: opts.accountId, password: opts.password },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  login
    .command("qr")
    .description("发起扫码登录（POST /api/accounts/login/qr）")
    .option("-d, --data <json>", "可选参数 JSON（group_id / proxy_id 等）")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/accounts/login/qr", {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  login
    .command("qr-poll <loginId>")
    .description("轮询扫码登录状态（GET /api/accounts/login/qr/{id}）")
    .action(async (loginId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/accounts/login/qr/${loginId}`), cmd);
    });

  login
    .command("qr-cancel <loginId>")
    .description("取消扫码登录（POST /api/accounts/login/qr/{id}/cancel）")
    .action(async (loginId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/login/qr/${loginId}/cancel`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  login
    .command("qr-password <loginId>")
    .description("提交扫码两步密码（POST /api/accounts/login/qr/{id}/password）")
    .requiredOption("--password <pwd>", "两步验证密码")
    .action(async (loginId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/accounts/login/qr/${loginId}/password`, {
          body: { password: opts.password },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
