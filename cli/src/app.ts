import { Command } from "commander";
import { registerAccountCommands } from "./commands/accounts.js";
import { registerAdminCommands } from "./commands/admin.js";
import { registerAuthCommands } from "./commands/auth.js";
import { registerBotAndRelayCommands } from "./commands/botsRelays.js";
import { registerCampaignCommands } from "./commands/campaigns.js";
import { registerDashboardCommands } from "./commands/dashboard.js";
import { registerDialogCommands } from "./commands/dialogs.js";
import { registerExportCommands } from "./commands/export.js";
import { registerGroupIntelCommands } from "./commands/groupIntel.js";
import { registerGroupCommands } from "./commands/groups.js";
import { registerMaterialCommands } from "./commands/materials.js";
import { registerMetaCommands } from "./commands/meta.js";
import { registerNetworkCommands } from "./commands/network.js";
import { registerScheduleCommands } from "./commands/schedules.js";
import { registerSkillCommands } from "./commands/skill.js";
import { registerTaskCommands } from "./commands/tasks.js";

export const CLI_VERSION = "0.7.0";

/**
 * 兼容 Postiz 风格的冒号子命令写法：
 * - `tgcc auth:status` -> `tgcc auth status`
 * - `tgcc materials:upload ./a.png` -> `tgcc materials upload ./a.png`
 * - `tgcc accounts:bulk:check --all` -> `tgcc accounts bulk check --all`
 *
 * 只展开位于所有 flag 之前的首个命令路径 token，且绝不触碰 URL（包含 ://）或选项值。
 */
export function normalizeArgv(argv: string[]): string[] {
  if (argv.length < 3) return argv;
  const out = [...argv];
  const flagsWithValues = new Set([
    "--url",
    "--key",
    "--profile",
    "--fields",
    "--timeout",
  ]);
  let idx = 2;
  while (idx < out.length) {
    const token = out[idx];
    if (token === "--") break;
    if (token.startsWith("-")) {
      idx += flagsWithValues.has(token) ? 2 : 1;
      continue;
    }
    if (token.includes(":") && !token.includes("://") && !token.includes("/")) {
      const parts = token.split(":").filter(Boolean);
      if (parts.length > 1) {
        out.splice(idx, 1, ...parts);
      }
    }
    break;
  }
  return out;
}

export function buildProgram(): Command {
  const program = new Command();
  program
    .name("tgcc")
    .description("wikifxtg云控全功能 CLI —— 支持 AI 助手与终端自动化操作全部后台模块")
    .version(CLI_VERSION)
    .option("--url <url>", "覆盖云控后台地址（优先级高于 TGCC_API_URL）")
    .option("--key <apiKey>", "覆盖 API Key 或 JWT（优先级高于 TGCC_API_KEY）")
    .option("--profile <name>", "选择本地配置 Profile（默认 default）")
    .option("--json", "强制输出标准 JSON（管道/非终端模式默认即 JSON）")
    .option("--table", "在终端中以表格形式展示列表")
    .option("--compact", "输出单行紧凑 JSON")
    .option("--fields <cols>", "只保留指定字段（逗号分隔），减少 AI 上下文占用")
    .option("--timeout <sec>", "HTTP 请求超时秒数", "60")
    .option("--dry-run", "仅打印待发送的 HTTP 请求与参数，不真正提交写操作")
    .option("-v, --verbose", "向 stderr 打印请求调试日志");

  registerAuthCommands(program);
  registerDashboardCommands(program);
  registerAccountCommands(program);
  registerGroupCommands(program);
  registerNetworkCommands(program);
  registerMaterialCommands(program);
  registerCampaignCommands(program);
  registerScheduleCommands(program);
  registerGroupIntelCommands(program);
  registerDialogCommands(program);
  registerTaskCommands(program);
  registerBotAndRelayCommands(program);
  registerAdminCommands(program);
  registerExportCommands(program);
  registerSkillCommands(program);
  registerMetaCommands(program);

  return program;
}
