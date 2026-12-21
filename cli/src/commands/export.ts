import { Command } from "commander";
import { collect, compactObj, createClient, emit, parseBool, parseNumber } from "../utils.js";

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

export function registerExportCommands(program: Command): void {
  const exp = program.command("export").description("导出 CSV 报表（账号 / 会话 / 消息 / 任务 / 审计 / 群档案）");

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
}
