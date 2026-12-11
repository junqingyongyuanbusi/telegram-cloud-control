import { Command } from "commander";
import { compactObj, createClient, emit, parseNumber } from "../utils.js";

export function registerDashboardCommands(program: Command): void {
  program
    .command("dashboard")
    .description("工作台汇总（GET /api/dashboard）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/dashboard"), cmd);
    });

  program
    .command("trends")
    .description("指标趋势（在线 / 异常 / 任务成败，GET /api/metrics/trends）")
    .option("--hours <n>", "最近多少小时")
    .option("--bucket <minutes>", "聚合桶（分钟）")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/metrics/trends", {
          query: compactObj({
            hours: parseNumber(opts.hours),
            bucket: parseNumber(opts.bucket),
          }),
        }),
        cmd,
      );
    });

  program
    .command("health")
    .description("后端存活探针（GET /health，无需鉴权）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/health", { auth: false, rawPath: true }), cmd);
    });

  program
    .command("ready")
    .description("后端就绪探针（Postgres / Redis，GET /ready，无需鉴权）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/ready", { auth: false, rawPath: true }), cmd);
    });
}
