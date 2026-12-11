import { Command } from "commander";
import {
  compactObj,
  createClient,
  emit,
  parseBool,
  parseJsonInput,
  parseNumber,
} from "../utils.js";

export function registerScheduleCommands(program: Command): void {
  const schedules = program.command("schedules").description("定时发布计划（支持 interval / daily / once 一次性定时）");

  schedules
    .command("list")
    .description("查看定时计划列表（GET /api/campaigns/schedules）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/campaigns/schedules"), cmd);
    });

  schedules
    .command("create")
    .description("新建定时发布计划（POST /api/campaigns/schedules）")
    .option("--action <action>", "动作：material_send | group_broadcast | bulk_pm", "material_send")
    .option("-n, --name <name>", "计划名")
    .option("--repeat <kind>", "重复方式：interval | daily | once", "interval")
    .option("--interval <minutes>", "间隔分钟数（interval 模式）")
    .option("--daily-time <HH:MM>", "每日定点时刻（daily 模式，如 10:00）")
    .option("-s, --run-at <iso>", "一次性指定时间（once 模式，ISO-8601 如 2026-12-15T10:00:00+08:00）")
    .option("--total-runs <n>", "总执行次数上限（0=不限，once 默认 1）")
    .option("--send-window <win>", "发送时间窗，如 09:00-22:00")
    .option("--start-in <minutes>", "多少分钟后首次执行（interval 模式）")
    .option("--disabled", "以暂停态创建（默认直接启用）")
    .option("--payload <json>", "动作请求体 JSON 或 @file.json")
    .option("-j, --json-file <file>", "完整 ScheduleCreateRequest JSON 文件")
    .option("-d, --data <json>", "完整 ScheduleCreateRequest JSON 字符串或 @file.json")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data, opts.jsonFile);
      const nestedPayload = opts.payload ? parseJsonInput(opts.payload) : undefined;
      const body = compactObj({
        ...base,
        ...(opts.action && !base.action ? { action: opts.action } : {}),
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.repeat && !base.repeat_kind ? { repeat_kind: opts.repeat } : {}),
        ...(opts.runAt ? { repeat_kind: opts.repeat === "interval" && !base.repeat_kind ? "once" : (opts.repeat || base.repeat_kind), run_at: opts.runAt } : {}),
        ...(opts.interval ? { interval_minutes: parseNumber(opts.interval) } : {}),
        ...(opts.dailyTime ? { daily_time: opts.dailyTime } : {}),
        ...(opts.totalRuns !== undefined ? { total_runs: parseNumber(opts.totalRuns) } : {}),
        ...(opts.sendWindow ? { send_window: opts.sendWindow } : {}),
        ...(opts.startIn !== undefined ? { start_in_minutes: parseNumber(opts.startIn) } : {}),
        ...(opts.disabled ? { enabled: false } : {}),
        ...(nestedPayload ? { payload: nestedPayload } : {}),
      });
      emit(
        await client.request("POST", "/api/campaigns/schedules", {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  schedules
    .command("update <scheduleId>")
    .description("修改定时计划节奏 / 开关（PATCH /api/campaigns/schedules/{id}）")
    .option("-n, --name <name>", "新名称")
    .option("--repeat <kind>", "interval | daily | once")
    .option("--interval <minutes>", "间隔分钟数")
    .option("--daily-time <HH:MM>", "每日定点时刻")
    .option("-s, --run-at <iso>", "一次性执行时间（ISO-8601）")
    .option("--total-runs <n>", "总执行次数上限")
    .option("--send-window <win>", "发送时间窗")
    .option("--enabled <bool>", "启用/暂停（true/false）")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (scheduleId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data);
      const body = compactObj({
        ...base,
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.repeat ? { repeat_kind: opts.repeat } : {}),
        ...(opts.interval ? { interval_minutes: parseNumber(opts.interval) } : {}),
        ...(opts.dailyTime ? { daily_time: opts.dailyTime } : {}),
        ...(opts.runAt ? { run_at: opts.runAt } : {}),
        ...(opts.totalRuns !== undefined ? { total_runs: parseNumber(opts.totalRuns) } : {}),
        ...(opts.sendWindow !== undefined ? { send_window: opts.sendWindow } : {}),
        ...(opts.enabled !== undefined ? { enabled: parseBool(opts.enabled) } : {}),
      });
      emit(
        await client.request("PATCH", `/api/campaigns/schedules/${scheduleId}`, {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  schedules
    .command("enable <scheduleId>")
    .description("启用定时计划")
    .action(async (scheduleId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/campaigns/schedules/${scheduleId}`, {
          body: { enabled: true },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  schedules
    .command("disable <scheduleId>")
    .description("暂停定时计划")
    .action(async (scheduleId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/campaigns/schedules/${scheduleId}`, {
          body: { enabled: false },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  schedules
    .command("run-now <scheduleId>")
    .description("立即执行一次定时计划（POST /api/campaigns/schedules/{id}/run-now）")
    .action(async (scheduleId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/campaigns/schedules/${scheduleId}/run-now`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  schedules
    .command("delete <scheduleId>")
    .description("删除定时计划（DELETE /api/campaigns/schedules/{id}）")
    .action(async (scheduleId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/campaigns/schedules/${scheduleId}`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
