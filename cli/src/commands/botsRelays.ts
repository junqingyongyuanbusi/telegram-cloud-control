import { Command } from "commander";
import { compactObj, createClient, emit, parseCsv, parseJsonInput } from "../utils.js";

export function registerBotAndRelayCommands(program: Command): void {
  const bots = program.command("bots").description("官方 Bot 管理（需管理员）");

  bots
    .command("list")
    .description("Bot 列表（GET /api/bots）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/bots"), cmd);
    });

  bots
    .command("create")
    .description("新建 Bot（POST /api/bots）")
    .option("-n, --name <name>", "名称")
    .option("--token <token>", "BotFather Token")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.token ? { token: opts.token } : {}),
      });
      emit(await client.request("POST", "/api/bots", { body, dryRun: globals.dryRun }), cmd);
    });

  bots
    .command("update <botId>")
    .description("修改 Bot（PATCH /api/bots/{id}）")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (botId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/bots/${botId}`, {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  bots
    .command("delete <botId>")
    .description("删除 Bot（DELETE /api/bots/{id}）")
    .action(async (botId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(await client.request("DELETE", `/api/bots/${botId}`, { dryRun: globals.dryRun }), cmd);
    });

  bots
    .command("webhook <botId>")
    .description("注册或删除 Telegram Webhook（POST /api/bots/{id}/webhook）")
    .option("--delete", "删除 Webhook")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (botId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.delete ? { action: "delete" } : {}),
      });
      emit(
        await client.request("POST", `/api/bots/${botId}/webhook`, {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  bots
    .command("check <botId>")
    .description("重新 getMe 校验 Bot（GET /api/bots/{id}/check）")
    .action(async (botId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/bots/${botId}/check`), cmd);
    });

  const relays = program.command("relays").description("消息中继转发与 Bot 群发");

  relays
    .command("list")
    .description("转发规则列表（GET /api/relays）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/relays"), cmd);
    });

  relays
    .command("create")
    .description("新建转发规则（POST /api/relays）")
    .option("-d, --data <json>", "规则 JSON 或 @file.json")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/relays", {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  relays
    .command("update <routeId>")
    .description("修改转发规则（PATCH /api/relays/{id}）")
    .option("-d, --data <json>", "更新 JSON")
    .action(async (routeId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/relays/${routeId}`, {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  relays
    .command("delete <routeId>")
    .description("删除转发规则（DELETE /api/relays/{id}）")
    .action(async (routeId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/relays/${routeId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  relays
    .command("test")
    .description("发送测试转发消息（POST /api/relays/test）")
    .option("-d, --data <json>", "请求 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/relays/test", {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  relays
    .command("links")
    .description("查看转发记录映射（GET /api/relays/links）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/relays/links"), cmd);
    });

  relays
    .command("bot-broadcast")
    .description("用 Bot 群发或转发到多个群（POST /api/relays/bot-broadcast）")
    .option("--bot-id <id>", "Bot ID")
    .option("--targets <list>", "目标群（逗号分隔）")
    .option("-t, --text <text>", "发送内容")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.botId ? { bot_id: opts.botId } : {}),
        ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
        ...(opts.text ? { text: opts.text } : {}),
      });
      emit(
        await client.request("POST", "/api/relays/bot-broadcast", { body, dryRun: globals.dryRun }),
        cmd,
      );
    });
}
