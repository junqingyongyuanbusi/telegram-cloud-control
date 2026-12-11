import { Command } from "commander";
import { CliError, ExitCode } from "../client.js";
import {
  compactObj,
  createClient,
  emit,
  parseBool,
  parseCsv,
  parseNumber,
  sleep,
} from "../utils.js";

const TERMINAL_TASK_STATUSES = new Set(["succeeded", "failed", "cancelled"]);

export function registerTaskCommands(program: Command): void {
  const tasks = program.command("tasks").description("任务队列：查看、日志、重试、取消与轮询盯盘");

  tasks
    .command("list")
    .description("任务列表（GET /api/tasks）")
    .option("--status <status>", "状态过滤：pending | running | succeeded | failed | cancelled")
    .option("--type <type>", "任务类型过滤")
    .option("--account-id <id>", "账号 ID")
    .option("--batch <batchId>", "按批次 ID 过滤")
    .option("--only-failed", "仅失败任务")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/tasks", {
          query: compactObj({
            status: opts.status,
            type: opts.type,
            account_id: opts.accountId,
            batch: opts.batch,
            only_failed: opts.onlyFailed ? true : undefined,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  tasks
    .command("get <taskId>")
    .description("任务详情（GET /api/tasks/{id}）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/tasks/${taskId}`), cmd);
    });

  tasks
    .command("logs <taskId>")
    .description("查看任务执行实时日志（GET /api/tasks/{id}/logs）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/tasks/${taskId}/logs`), cmd);
    });

  tasks
    .command("retry <taskId>")
    .description("重试单条任务（POST /api/tasks/{id}/retry）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/tasks/${taskId}/retry`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  tasks
    .command("bulk-retry")
    .description("批量重试任务（最多 200 条，POST /api/tasks/bulk/retry）")
    .requiredOption("--task-ids <ids>", "任务 ID（逗号分隔）")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/tasks/bulk/retry", {
          body: { task_ids: parseCsv(opts.taskIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  tasks
    .command("cancel <taskId>")
    .description("取消单条任务（POST /api/tasks/{id}/cancel）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/tasks/${taskId}/cancel`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  tasks
    .command("watch")
    .description("轮询等待单个任务（--task-id）或整批发布（--batch）进入终态")
    .option("--task-id <id>", "监听单条任务")
    .option("--batch <batchId>", "监听整个发布批次")
    .option("--interval <sec>", "轮询间隔秒数", "3")
    .option("--max-wait <sec>", "最长等待秒数", "300")
    .action(async (opts, cmd) => {
      if (!opts.taskId && !opts.batch) {
        throw new CliError("请提供 --task-id 或 --batch", ExitCode.USAGE);
      }
      const { client } = createClient(cmd);
      const intervalMs = Math.max(1000, (parseNumber(opts.interval) || 3) * 1000);
      const deadline = Date.now() + Math.max(5, parseNumber(opts.maxWait) || 300) * 1000;

      while (true) {
        if (opts.taskId) {
          const task = await client.request<{ status?: string }>(
            "GET",
            `/api/tasks/${opts.taskId}`,
          );
          if (task.status && TERMINAL_TASK_STATUSES.has(task.status)) {
            emit(task, cmd);
            return;
          }
          if (Date.now() >= deadline) {
            emit({ timed_out: true, task }, cmd);
            return;
          }
        } else if (opts.batch) {
          const batch = await client.request<{
            items?: Array<{ status?: string }>;
            pending?: number;
            running?: number;
          }>("GET", `/api/campaigns/batches/${opts.batch}`);
          const active =
            (batch.pending ?? 0) +
            (batch.running ?? 0) +
            (batch.items || []).filter((i) => i.status && !TERMINAL_TASK_STATUSES.has(i.status))
              .length;
          if (active === 0) {
            emit(batch, cmd);
            return;
          }
          if (Date.now() >= deadline) {
            emit({ timed_out: true, batch }, cmd);
            return;
          }
        }
        await sleep(intervalMs);
      }
    });
}
