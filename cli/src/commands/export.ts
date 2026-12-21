import { Command } from "commander";
import { CliError, ExitCode } from "../client.js";
import { collect, compactObj, createClient, emit, parseBool, parseCsv, parseNumber } from "../utils.js";

function parseQueryPairs(pairs: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const raw of pairs) {
    const idx = raw.indexOf("=");
    if (idx > 0) {
      out[raw.slice(0, idx).trim()] = raw.slice(idx + 1).trim();
    }
  }
  return out;
}

export function addGroupProfileExportOptions(cmd: Command): Command {
  return cmd
    .option("-q, --query <q>", "关键词筛选（群名 / 用户名 / 简介）")
    .option("--kind <kind>", "群类型：megagroup | group | chat | channel")
    .option("--lang <language>", "语言码，如 en / vi / th / id / zh")
    .option("--country <country>", "国家/地区码，如 TH / VN / US")
    .option("--country-source <source>", "国家来源：target | inferred")
    .option("--account-id <id>", "按采集账号 ID 筛选")
    .option("--min-members <n>", "最小成员数")
    .option("--speakable [bool]", "仅可发言群（不传值默认为 true）")
    .option("--public-only [bool]", "仅公开群（不传值默认为 true）")
    .option("--sort <field>", "排序字段：collected_at | member_count | title | created_at")
    .option("--order <dir>", "排序方向：asc | desc")
    .option("--param <k=v>", "附加筛选参数（可重复）", collect, [])
    .option("-o, --output <file>", "输出 CSV 路径（传 - 打印到 stdout，默认 ./group_profiles.csv）");
}

export function buildGroupProfileExportQuery(opts: Record<string, any>): Record<string, unknown> {
  return compactObj({
    ...parseQueryPairs(opts.param || []),
    q: opts.query,
    kind: opts.kind,
    language: opts.lang,
    country: opts.country,
    country_source: opts.countrySource,
    account_id: opts.accountId,
    min_members: parseNumber(opts.minMembers),
    speakable: opts.speakable === true ? true : parseBool(opts.speakable),
    public_only: opts.publicOnly === true ? true : parseBool(opts.publicOnly),
    sort: opts.sort,
    order: opts.order,
  });
}

const PRIVATE_EXPORT_MODE_ALIASES: Record<string, "contacts_csv" | "messages_csv" | "messages_zip"> = {
  contacts: "contacts_csv",
  contacts_csv: "contacts_csv",
  messages: "messages_csv",
  messages_csv: "messages_csv",
  zip: "messages_zip",
  messages_zip: "messages_zip",
};

export function resolvePrivateDialogExportMode(raw?: string): "contacts_csv" | "messages_csv" | "messages_zip" {
  const key = (raw || "messages").trim().toLowerCase();
  const mapped = PRIVATE_EXPORT_MODE_ALIASES[key];
  if (!mapped) {
    throw new CliError(
      `不支持的导出模式：${raw}（可选：contacts | messages | zip，或 contacts_csv | messages_csv | messages_zip）`,
      ExitCode.USAGE,
    );
  }
  return mapped;
}

export function defaultPrivateDialogExportFile(mode: "contacts_csv" | "messages_csv" | "messages_zip"): string {
  if (mode === "contacts_csv") return "./private_contacts.csv";
  if (mode === "messages_zip") return "./private_chats.zip";
  return "./private_messages.csv";
}

export function addPrivateDialogExportOptions(cmd: Command): Command {
  return cmd
    .option("--mode <mode>", "导出模式：messages（记录汇总 CSV，默认）| contacts（对象清单 CSV）| zip（按会话分文件打包）", "messages")
    .option("--dialog-ids <ids>", "指定导出的私信会话 ID（逗号分隔，可重复传入）", collect, [])
    .option("--channel <channel>", "按通道过滤：user_account | bot")
    .option("--account-id <id>", "按归属账号 ID 过滤")
    .option("--bot-id <id>", "按归属 Bot ID 过滤")
    .option("-q, --query <q>", "关键词筛选（对方 / 用户名 / 正文）")
    .option("--only-unread [bool]", "仅导出有未读的私信（不传值默认为 true）")
    .option("--only-with-username [bool]", "仅导出对方有 @username 的私信（不传值默认为 true）")
    .option("--from <iso>", "消息起始时间（ISO8601，如 2026-12-01T00:00:00Z）")
    .option("--to <iso>", "消息结束时间（ISO8601）")
    .option("--sort <field>", "会话排序字段：last_message_at | created_at | title | unread_count")
    .option("--order <dir>", "排序方向：asc | desc")
    .option("--preview", "仅查询导出范围统计预览（不下载文件）")
    .option("-o, --output <file>", "输出文件路径（传 - 打印到 stdout；默认按模式自动命名）");
}

export function buildPrivateDialogExportPayload(opts: Record<string, any>): {
  mode: "contacts_csv" | "messages_csv" | "messages_zip";
  filter: Record<string, unknown>;
  body: Record<string, unknown>;
} {
  const mode = resolvePrivateDialogExportMode(opts.mode);
  const dialogIds = parseCsv(opts.dialogIds);
  const filter = compactObj({
    dialog_ids: dialogIds,
    channel: opts.channel,
    account_id: opts.accountId,
    bot_id: opts.botId,
    q: opts.query,
    only_unread: opts.onlyUnread === true ? true : parseBool(opts.onlyUnread),
    only_with_username: opts.onlyWithUsername === true ? true : parseBool(opts.onlyWithUsername),
    from: opts.from,
    to: opts.to,
  });
  const body = compactObj({
    ...filter,
    mode,
    sort: opts.sort,
    order: opts.order,
  });
  return { mode, filter, body };
}

export async function runPrivateDialogExportAction(opts: Record<string, any>, cmd: Command): Promise<void> {
  const { client, globals } = createClient(cmd);
  const { mode, filter, body } = buildPrivateDialogExportPayload(opts);
  if (opts.preview) {
    emit(
      await client.request("POST", "/api/export/private-dialogs/preview", {
        body: filter,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
    return;
  }
  const outFile = opts.output || defaultPrivateDialogExportFile(mode);
  const res = await client.download("/api/export/private-dialogs", {
    method: "POST",
    body,
    outFile,
    dryRun: globals.dryRun,
  });
  if (opts.output !== "-") emit(res, cmd);
}

export function registerExportCommands(program: Command): void {
  const exp = program.command("export").description("导出 CSV / ZIP 报表（账号 / 会话 / 私信 / 消息 / 任务 / 审计 / 群档案）");

  const targets: Array<[string, string, string]> = [
    ["accounts", "/api/export/accounts.csv", "导出账号 CSV"],
    ["dialogs", "/api/export/dialogs.csv", "导出会话 CSV"],
    ["messages", "/api/export/messages.csv", "导出消息 CSV"],
    ["tasks", "/api/export/tasks.csv", "导出任务 CSV"],
    ["audit", "/api/export/audit.csv", "导出审计 CSV"],
  ];

  for (const [name, endpoint, desc] of targets) {
    exp
      .command(name)
      .description(`${desc}（GET ${endpoint}）`)
      .option("-q, --query <q>", "关键词筛选")
      .option("--param <k=v>", "附加筛选参数（可重复，如 --param status=failed）", collect, [])
      .option("-o, --output <file>", `输出 CSV 路径（传 - 打印到 stdout，默认 ./${name}.csv）`)
      .action(async (opts, cmd) => {
        const { client } = createClient(cmd);
        const query = compactObj({
          ...parseQueryPairs(opts.param || []),
          q: opts.query,
        });
        const res = await client.download(endpoint, {
          query,
          outFile: opts.output || `./${name}.csv`,
        });
        if (opts.output !== "-") emit(res, cmd);
      });
  }

  addGroupProfileExportOptions(
    exp
      .command("group-profiles")
      .description("导出群档案 CSV（支持筛选或全量导出，GET /api/export/group-profiles.csv）"),
  ).action(async (opts, cmd) => {
    const { client } = createClient(cmd);
    const res = await client.download("/api/export/group-profiles.csv", {
      query: buildGroupProfileExportQuery(opts),
      outFile: opts.output || "./group_profiles.csv",
    });
    if (opts.output !== "-") emit(res, cmd);
  });

  addPrivateDialogExportOptions(
    exp
      .command("private-chats")
      .description(
        "导出私信记录或对象清单（含对方 @username + 账号 ID，支持按会话勾选，POST /api/export/private-dialogs）",
      ),
  ).action(runPrivateDialogExportAction);
}
