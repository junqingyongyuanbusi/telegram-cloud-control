import { Command } from "commander";
import { CliError, ExitCode } from "../client.js";
import { collect, compactObj, createClient, emit, parseCsv, parseJsonInput, parseNumber } from "../utils.js";
import { addPrivateDialogExportOptions, runPrivateDialogExportAction } from "./export.js";

export function registerDialogCommands(program: Command): void {
  const dialogs = program.command("dialogs").description("会话、客服收件箱与 AI 草稿");

  dialogs
    .command("list")
    .description("会话列表（GET /api/dialogs）")
    .option("--account-id <id>", "按账号过滤")
    .option("--kind <kind>", "private | group")
    .option("-q, --query <q>", "关键词")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/dialogs", {
          query: compactObj({
            account_id: opts.accountId,
            kind: opts.kind,
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  dialogs
    .command("inbox")
    .description("客服收件箱（未读优先，GET /api/dialogs/inbox）")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/dialogs/inbox", {
          query: compactObj({
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  dialogs
    .command("get <dialogId>")
    .description("会话详情（GET /api/dialogs/{id}）")
    .action(async (dialogId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/dialogs/${dialogId}`), cmd);
    });

  dialogs
    .command("messages <dialogId>")
    .description("拉取会话历史消息（GET /api/dialogs/{id}/messages）")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "50")
    .action(async (dialogId: string, opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", `/api/dialogs/${dialogId}/messages`, {
          query: compactObj({
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  dialogs
    .command("read <dialogId>")
    .description("清零未读数（POST /api/dialogs/{id}/read）")
    .action(async (dialogId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/dialogs/${dialogId}/read`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  dialogs
    .command("sync <dialogId>")
    .description("同步该会话历史消息（POST /api/dialogs/{id}/sync）")
    .action(async (dialogId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/dialogs/${dialogId}/sync`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  dialogs
    .command("sync-batch")
    .description("批量排队拉取多个会话的历史消息（POST /api/dialogs/sync/batch）")
    .option("--dialog-ids <ids>", "会话 ID 列表（逗号分隔，可重复传入）", collect, [])
    .option("--limit <n>", "每个会话拉取最近 N 条（1-500）", "100")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const dialogIds = parseCsv(opts.dialogIds);
      if (!dialogIds?.length) {
        throw new CliError("请通过 --dialog-ids 提供至少一个会话 ID", ExitCode.USAGE);
      }
      emit(
        await client.request("POST", "/api/dialogs/sync/batch", {
          body: compactObj({
            dialog_ids: dialogIds,
            limit: parseNumber(opts.limit),
          }),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  addPrivateDialogExportOptions(
    dialogs
      .command("export-private")
      .description(
        "导出私信记录或对象清单（等价于 export:private-chats，POST /api/export/private-dialogs）",
      ),
  ).action(runPrivateDialogExportAction);

  dialogs
    .command("drafts <dialogId>")
    .description("查看会话待发草稿（GET /api/dialogs/{id}/drafts）")
    .action(async (dialogId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/dialogs/${dialogId}/drafts`), cmd);
    });

  dialogs
    .command("draft-create <dialogId>")
    .description("生成 AI 回复草稿（POST /api/dialogs/{id}/draft）")
    .option("--prompt <text>", "补充提示词")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (dialogId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.prompt ? { prompt: opts.prompt } : {}),
      });
      emit(
        await client.request("POST", `/api/dialogs/${dialogId}/draft`, {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  dialogs
    .command("draft-delete <draftId>")
    .description("丢弃草稿（DELETE /api/drafts/{id}）")
    .action(async (draftId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/drafts/${draftId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  const messages = program.command("messages").description("跨会话消息搜索与单条发送");

  messages
    .command("search")
    .description("跨会话搜索消息（GET /api/messages）")
    .option("-q, --query <q>", "关键词")
    .option("--account-id <id>", "按账号过滤")
    .option("--dialog-id <id>", "按会话过滤")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/messages", {
          query: compactObj({
            q: opts.query,
            account_id: opts.accountId,
            dialog_id: opts.dialogId,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  messages
    .command("send")
    .description("发送单条消息（POST /api/messages/send）")
    .option("--dialog-id <id>", "会话 ID")
    .option("-t, --text <text>", "消息正文")
    .option("--draft-id <id>", "关联草稿 ID")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.dialogId ? { dialog_id: opts.dialogId } : {}),
        ...(opts.text ? { text: opts.text } : {}),
        ...(opts.draftId ? { draft_id: opts.draftId } : {}),
      });
      emit(
        await client.request("POST", "/api/messages/send", { body, dryRun: globals.dryRun }),
        cmd,
      );
    });
}
