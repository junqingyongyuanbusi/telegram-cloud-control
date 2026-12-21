import { Command } from "commander";
import { addGroupProfileExportOptions, buildGroupProfileExportQuery } from "./export.js";
import {
  buildScopePayload,
  compactObj,
  createClient,
  emit,
  parseBool,
  parseCsv,
  parseJsonInput,
  parseNumber,
} from "../utils.js";

export function registerGroupIntelCommands(program: Command): void {
  const gi = program.command("group-intel").description("群情报：精准找群、群档案、采集、关键词监听、自动回复与打包导出");

  gi.command("stats")
    .description("群情报概览（GET /api/group-intel/stats）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/group-intel/stats"), cmd);
    });

  gi.command("library")
    .description("群资源库检索（GET /api/group-intel/library）")
    .option("-q, --query <q>", "关键词")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/library", {
          query: compactObj({
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  gi.command("profiles")
    .description("群档案列表（按类型/语言/国家/人数/可发言筛选，GET /api/group-intel/profiles）")
    .option("-q, --query <q>", "关键词")
    .option("--kind <kind>", "群类型：megagroup | group | chat | channel")
    .option("--lang <language>", "语言码，如 vi / en / th / id / zh")
    .option("--country <country>", "国家筛选")
    .option("--min-members <n>", "最小成员数")
    .option("--speakable [bool]", "仅可发言群（默认 true）")
    .option("--public-only [bool]", "仅公开群")
    .option("--sort <field>", "collected_at | member_count | title | created_at")
    .option("--order <dir>", "asc | desc")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/profiles", {
          query: compactObj({
            q: opts.query,
            kind: opts.kind,
            language: opts.lang,
            country: opts.country,
            min_members: parseNumber(opts.minMembers),
            speakable: opts.speakable === true ? true : parseBool(opts.speakable),
            public_only: opts.publicOnly === true ? true : parseBool(opts.publicOnly),
            sort: opts.sort,
            order: opts.order,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  gi.command("profile <profileId>")
    .description("群档案详情（GET /api/group-intel/profiles/{id}）")
    .action(async (profileId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/group-intel/profiles/${profileId}`), cmd);
    });

  gi.command("members <profileId>")
    .description("群成员名单（GET /api/group-intel/profiles/{id}/members）")
    .option("-q, --query <q>", "搜索成员")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "50")
    .action(async (profileId: string, opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", `/api/group-intel/profiles/${profileId}/members`, {
          query: compactObj({
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  gi.command("search-local")
    .description("本地群库全文检索（GET /api/group-intel/search/local）")
    .requiredOption("-q, --query <q>", "检索关键词")
    .option("--limit <n>", "条数", "30")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/search/local", {
          query: compactObj({ q: opts.query, limit: parseNumber(opts.limit) }),
        }),
        cmd,
      );
    });

  gi.command("search-precise")
    .description("发起精准找群任务（POST /api/group-intel/search/precise）")
    .option("--keywords <list>", "关键词（逗号分隔）")
    .option("--scope <scope>", "账号范围")
    .option("--all", "全部可用号")
    .option("--account-ids <ids>", "指定账号 ID")
    .option("-d, --data <json>", "完整请求 JSON 或 @file.json")
    .option("-j, --json-file <file>", "JSON 文件")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data, opts.jsonFile);
      const body = compactObj({
        ...buildScopePayload(opts),
        ...base,
        ...(opts.keywords ? { keywords: parseCsv(opts.keywords) } : {}),
      });
      emit(
        await client.request("POST", "/api/group-intel/search/precise", {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  gi.command("search-batch <batchId>")
    .description("精准找群批次汇总（GET /api/group-intel/search/batches/{id}）")
    .action(async (batchId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/group-intel/search/batches/${batchId}`), cmd);
    });

  gi.command("search-matches <taskId>")
    .description("查看单任务找群匹配结果（GET /api/group-intel/search/tasks/{id}/matches）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/group-intel/search/tasks/${taskId}/matches`), cmd);
    });

  gi.command("search-keywords <taskId>")
    .description("查看单任务实际跑过的搜索词（GET /api/group-intel/search/tasks/{id}/keywords）")
    .action(async (taskId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/group-intel/search/tasks/${taskId}/keywords`), cmd);
    });

  gi.command("match-save <matchId>")
    .description("将找群匹配结果一键入库为群档案（POST /api/group-intel/search/matches/{id}/save）")
    .action(async (matchId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/group-intel/search/matches/${matchId}/save`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  gi.command("discovery-queries")
    .description("查搜索词绩效统计（GET /api/group-intel/discovery/queries）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/group-intel/discovery/queries"), cmd);
    });

  gi.command("leads")
    .description("查看私群邀请线索（GET /api/group-intel/discovery/leads）")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/discovery/leads", {
          query: compactObj({
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  const postJobCommands: Array<[string, string, string]> = [
    ["collect", "/api/group-intel/collect", "批量采集群情报与成员"],
    ["inspect", "/api/group-intel/inspect-groups", "批量体检群链接（只读筛群）"],
    ["collect-messages", "/api/group-intel/collect-messages", "采集群内对话消息"],
    ["collect-link", "/api/group-intel/collect-link", "按群链接采集群成员"],
  ];

  for (const [name, endpoint, desc] of postJobCommands) {
    gi.command(name)
      .description(`${desc}（POST ${endpoint}）`)
      .option("--scope <scope>", "账号范围")
      .option("--all", "全部可用号")
      .option("--account-ids <ids>", "指定账号 ID")
      .option("--targets <list>", "目标群/链接（逗号分隔）")
      .option("-d, --data <json>", "原始 JSON 或 @file.json")
      .option("-j, --json-file <file>", "JSON 文件")
      .action(async (opts, cmd) => {
        const { client, globals } = createClient(cmd);
        const base = parseJsonInput(opts.data, opts.jsonFile);
        const body = compactObj({
          ...buildScopePayload(opts),
          ...base,
          ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
        });
        emit(await client.request("POST", endpoint, { body, dryRun: globals.dryRun }), cmd);
      });
  }

  gi.command("events")
    .description("入退群事件流（GET /api/group-intel/events）")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/events", {
          query: compactObj({
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  gi.command("jobs")
    .description("查看群情报采集任务进度（GET /api/group-intel/jobs）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/group-intel/jobs"), cmd);
    });

  const watches = gi.command("watches").description("关键词监听规则管理");
  watches
    .command("list")
    .description("规则列表（GET /api/group-intel/keyword-watches）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/group-intel/keyword-watches"), cmd);
    });
  watches
    .command("create")
    .description("新建关键词监听规则（POST /api/group-intel/keyword-watches）")
    .option("-d, --data <json>", "规则 JSON 或 @file.json")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/group-intel/keyword-watches", {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
  watches
    .command("update <watchId>")
    .description("修改监听规则（PATCH /api/group-intel/keyword-watches/{id}）")
    .option("-d, --data <json>", "更新 JSON")
    .action(async (watchId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/group-intel/keyword-watches/${watchId}`, {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
  watches
    .command("delete <watchId>")
    .description("删除监听规则（DELETE /api/group-intel/keyword-watches/{id}）")
    .action(async (watchId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/group-intel/keyword-watches/${watchId}`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  gi.command("hits")
    .description("关键词命中记录（GET /api/group-intel/keyword-hits）")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/group-intel/keyword-hits", {
          query: compactObj({
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
          }),
        }),
        cmd,
      );
    });

  const replyRules = gi.command("reply-rules").description("关键词自动回复规则管理");
  replyRules
    .command("list")
    .description("规则列表（GET /api/group-intel/reply-rules）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/group-intel/reply-rules"), cmd);
    });
  replyRules
    .command("create")
    .description("新建自动回复规则（POST /api/group-intel/reply-rules）")
    .option("-d, --data <json>", "规则 JSON 或 @file.json")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/group-intel/reply-rules", {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
  replyRules
    .command("update <ruleId>")
    .description("修改自动回复规则（PATCH /api/group-intel/reply-rules/{id}）")
    .option("-d, --data <json>", "更新 JSON")
    .action(async (ruleId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/group-intel/reply-rules/${ruleId}`, {
          body: parseJsonInput(opts.data),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
  replyRules
    .command("delete <ruleId>")
    .description("删除自动回复规则（DELETE /api/group-intel/reply-rules/{id}）")
    .action(async (ruleId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/group-intel/reply-rules/${ruleId}`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  addGroupProfileExportOptions(
    gi
      .command("export-profiles")
      .description("导出群档案 CSV（支持筛选或全量导出，GET /api/export/group-profiles.csv）"),
  ).action(async (opts, cmd) => {
    const { client } = createClient(cmd);
    const res = await client.download("/api/export/group-profiles.csv", {
      query: buildGroupProfileExportQuery(opts),
      outFile: opts.output || "./group_profiles.csv",
    });
    if (opts.output !== "-") emit(res, cmd);
  });

  gi.command("export-members")
    .description("导出群成员 CSV（GET /api/group-intel/members.csv）")
    .option("--profile-id <id>", "按群档案 ID 过滤")
    .option("-o, --output <file>", "保存到本地 CSV（默认 ./group_members.csv）")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      const res = await client.download("/api/group-intel/members.csv", {
        query: compactObj({ profile_id: opts.profileId }),
        outFile: opts.output || "./group_members.csv",
      });
      if (opts.output !== "-") emit(res, cmd);
    });

  gi.command("export-zip")
    .description("打包下载群情报 ZIP（GET /api/group-intel/export.zip）")
    .option("-o, --output <file>", "保存到本地 ZIP（默认 ./group_intel_export.zip）")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      const res = await client.download("/api/group-intel/export.zip", {
        outFile: opts.output || "./group_intel_export.zip",
      });
      if (opts.output !== "-") emit(res, cmd);
    });
}
