import { Command } from "commander";
import { collect, compactObj, createClient, emit } from "../utils.js";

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

export function registerExportCommands(program: Command): void {
  const exp = program.command("export").description("导出 CSV 报表（账号 / 会话 / 消息 / 任务 / 审计）");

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
}
