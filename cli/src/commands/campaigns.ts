import { Command } from "commander";
import {
  buildScopePayload,
  collect,
  compactObj,
  createClient,
  emit,
  parseBool,
  parseCsv,
  parseJsonInput,
  parseNumber,
} from "../utils.js";

function addScopeOptions(cmd: Command): Command {
  return cmd
    .option("--scope <scope>", "账号范围：all 或 group:<分组ID>")
    .option("--all", "选中全部可见账号")
    .option("--group-id <id>", "按账号分组 ID 选择")
    .option("--account-ids <ids>", "指定账号 ID（逗号分隔）")
    .option("--dispatch <mode>", "派发模式：round_robin | each")
    .option("-d, --data <json>", "原始 JSON 或 @file.json（CLI 选项会覆盖同名字段）")
    .option("-j, --json-file <file>", "从 JSON 文件读取完整请求体");
}

export function registerCampaignCommands(program: Command): void {
  const campaigns = program.command("campaigns").description("触达中心：群发、素材发布、私信、加群、批次与复盘");

  addScopeOptions(
    campaigns
      .command("material-send")
      .description("素材群发（POST /api/campaigns/material-send）")
      .option("--material-id <id>", "指定素材 ID（与 --material-name 二选一）")
      .option("--material-name <name>", "同名素材池名（自动随机轮选）")
      .option("--targets <list>", "发送目标（逗号/换行分隔：@群 / chat_id / 邀请链接）")
      .option("--target-group <target>", "单群目标（兼容旧字段）")
      .option("--min-interval <sec>", "最小间隔秒数")
      .option("--max-interval <sec>", "最大间隔秒数")
      .option("--send-window <win>", "发送时间窗，如 09:00-22:00")
      .option("--ensure-membership <bool>", "不在群是否自动补加群（true/false）")
      .option("--auto-verify <bool>", "加群后自动过验证（true/false）")
      .option("--auto-handoff <bool>", "异常自动接力补号（true/false）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.dispatch ? { dispatch: opts.dispatch } : {}),
      ...(opts.materialId ? { material_id: opts.materialId } : {}),
      ...(opts.materialName ? { material_name: opts.materialName } : {}),
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
      ...(opts.targetGroup ? { target_group: opts.targetGroup } : {}),
      ...(opts.minInterval ? { min_interval: parseNumber(opts.minInterval) } : {}),
      ...(opts.maxInterval ? { max_interval: parseNumber(opts.maxInterval) } : {}),
      ...(opts.sendWindow ? { send_window: opts.sendWindow } : {}),
      ...(opts.ensureMembership !== undefined
        ? { ensure_membership: parseBool(opts.ensureMembership) }
        : {}),
      ...(opts.autoVerify !== undefined ? { auto_verify: parseBool(opts.autoVerify) } : {}),
      ...(opts.autoHandoff !== undefined ? { auto_handoff: parseBool(opts.autoHandoff) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/material-send", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("coverage")
      .description("素材群发覆盖率预检（POST /api/campaigns/material-send/coverage）")
      .option("--targets <list>", "目标群（逗号/换行分隔）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/material-send/coverage", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("group-broadcast")
      .description("批量群发（POST /api/campaigns/group-broadcast）")
      .option("--target-group <target>", "单个目标群")
      .option("--target-groups <list>", "多个目标群（逗号分隔）")
      .option("-t, --text <text>", "发送文本")
      .option("--texts <text>", "文本池（可重复传多次）", collect, [])
      .option("--material-id <id>", "可选附带素材 ID")
      .option("--parse-mode <mode>", "富文本模式：md | html")
      .option("--send-window <win>", "发送时间窗，如 09:00-22:00")
      .option("--only-members <bool>", "仅已入群账号发送（true/false）")
      .option("--ignore-active-hours <bool>", "跳过活跃时段限制（true/false）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targetGroup ? { target_group: opts.targetGroup } : {}),
      ...(opts.targetGroups ? { target_groups: parseCsv(opts.targetGroups) } : {}),
      ...(opts.text ? { text: opts.text } : {}),
      ...(opts.texts?.length ? { texts: opts.texts } : {}),
      ...(opts.materialId ? { material_id: opts.materialId } : {}),
      ...(opts.parseMode ? { parse_mode: opts.parseMode } : {}),
      ...(opts.sendWindow ? { send_window: opts.sendWindow } : {}),
      ...(opts.onlyMembers !== undefined ? { only_members: parseBool(opts.onlyMembers) } : {}),
      ...(opts.ignoreActiveHours !== undefined
        ? { ignore_active_hours: parseBool(opts.ignoreActiveHours) }
        : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/group-broadcast", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("bulk-pm")
      .description("批量私信（POST /api/campaigns/bulk-pm）")
      .option("--targets <list>", "目标列表（逗号分隔：@用户 / 手机号 / chat_id）")
      .option("-t, --text <text>", "发送文本")
      .option("--texts <text>", "文本池（可重复传多次）", collect, [])
      .option("--material-id <id>", "附带素材 ID")
      .option("--via-bot", "使用官方 Bot 群发")
      .option("--bot-id <id>", "Bot ID（配合 --via-bot）")
      .option("--send-window <win>", "发送时间窗")
      .option("--min-interval <sec>", "最小间隔秒数")
      .option("--max-interval <sec>", "最大间隔秒数"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.dispatch ? { dispatch: opts.dispatch } : {}),
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
      ...(opts.text ? { text: opts.text } : {}),
      ...(opts.texts?.length ? { texts: opts.texts } : {}),
      ...(opts.materialId ? { material_id: opts.materialId } : {}),
      ...(opts.viaBot ? { via_bot: true } : {}),
      ...(opts.botId ? { bot_id: opts.botId } : {}),
      ...(opts.sendWindow ? { send_window: opts.sendWindow } : {}),
      ...(opts.minInterval ? { min_interval: parseNumber(opts.minInterval) } : {}),
      ...(opts.maxInterval ? { max_interval: parseNumber(opts.maxInterval) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/bulk-pm", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("join-and-send")
      .description("加群群发流水线（POST /api/campaigns/join-and-send）")
      .option("--targets <list>", "群链接或 @公开群（逗号分隔）")
      .option("-t, --text <text>", "发送文本")
      .option("--material-id <id>", "可选素材 ID")
      .option("--accounts-per-wave <n>", "每轮账号数")
      .option("--groups-per-account <n>", "每号群数")
      .option("--delay-after-join <sec>", "加群后等待秒数"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.dispatch ? { dispatch: opts.dispatch } : {}),
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
      ...(opts.text ? { text: opts.text } : {}),
      ...(opts.materialId ? { material_id: opts.materialId } : {}),
      ...(opts.accountsPerWave ? { accounts_per_wave: parseNumber(opts.accountsPerWave) } : {}),
      ...(opts.groupsPerAccount ? { groups_per_account: parseNumber(opts.groupsPerAccount) } : {}),
      ...(opts.delayAfterJoin ? { delay_after_join: parseNumber(opts.delayAfterJoin) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/join-and-send", {
        body,
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("join-group")
      .description("批量加群（POST /api/campaigns/join-group）")
      .option("--targets <list>", "群链接或 @公开群"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/join-group", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("leave-group")
      .description("批量退群（POST /api/campaigns/leave-group）")
      .option("--targets <list>", "目标群"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/leave-group", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("force-add")
      .description("强拉进群（POST /api/campaigns/force-add）")
      .option("--target-group <group>", "目标群")
      .option("--users <list>", "成员列表（逗号分隔）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targetGroup ? { target_group: opts.targetGroup } : {}),
      ...(opts.users ? { users: parseCsv(opts.users) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/force-add", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("profile-update")
      .description("批量改账号资料（POST /api/campaigns/profile-update）"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    emit(
      await client.request("POST", "/api/campaigns/profile-update", {
        body: { ...buildScopePayload(opts), ...base },
        dryRun: globals.dryRun,
      }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("storm")
      .description("吵群连续发言（POST /api/campaigns/storm）")
      .option("--target-group <group>", "目标群")
      .option("--rounds <n>", "轮数"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targetGroup ? { target_group: opts.targetGroup } : {}),
      ...(opts.rounds ? { rounds: parseNumber(opts.rounds) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/storm", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  addScopeOptions(
    campaigns
      .command("persona")
      .description("拟人发言（POST /api/campaigns/persona）")
      .option("--target-group <group>", "目标群")
      .option("--persona <text>", "人设提示"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targetGroup ? { target_group: opts.targetGroup } : {}),
      ...(opts.persona ? { persona: opts.persona } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/persona", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  campaigns
    .command("generate-texts")
    .description("AI 生成话术池（POST /api/campaigns/generate-texts）")
    .option("--topic <topic>", "主题")
    .option("--style <style>", "风格")
    .option("--count <n>", "条数")
    .option("--language <lang>", "语言")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const base = parseJsonInput(opts.data);
      const body = compactObj({
        ...base,
        ...(opts.topic ? { topic: opts.topic } : {}),
        ...(opts.style ? { style: opts.style } : {}),
        ...(opts.count ? { count: parseNumber(opts.count) } : {}),
        ...(opts.language ? { language: opts.language } : {}),
      });
      emit(
        await client.request("POST", "/api/campaigns/generate-texts", {
          body,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  addScopeOptions(
    campaigns
      .command("join-missing")
      .description("补齐群覆盖（POST /api/campaigns/join-missing）")
      .option("--targets <list>", "目标群"),
  ).action(async (opts, cmd) => {
    const { client, globals } = createClient(cmd);
    const base = parseJsonInput(opts.data, opts.jsonFile);
    const body = compactObj({
      ...buildScopePayload(opts),
      ...base,
      ...(opts.targets ? { targets: parseCsv(opts.targets) } : {}),
    });
    emit(
      await client.request("POST", "/api/campaigns/join-missing", { body, dryRun: globals.dryRun }),
      cmd,
    );
  });

  campaigns
    .command("group-options")
    .description("可群发的群列表（GET /api/campaigns/group-options）")
    .option("-q, --query <q>", "关键词")
    .option("--limit <n>", "上限", "50")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/campaigns/group-options", {
          query: compactObj({ q: opts.query, limit: parseNumber(opts.limit) }),
        }),
        cmd,
      );
    });

  campaigns
    .command("batches")
    .description("发布批次列表（GET /api/campaigns/batches）")
    .option("--limit <n>", "条数", "20")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/campaigns/batches", {
          query: compactObj({ limit: parseNumber(opts.limit) }),
        }),
        cmd,
      );
    });

  campaigns
    .command("batch <batchId>")
    .description("发布批次详情（GET /api/campaigns/batches/{id}）")
    .action(async (batchId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/campaigns/batches/${batchId}`), cmd);
    });

  campaigns
    .command("batch-cancel <batchId>")
    .description("取消发布批次（POST /api/campaigns/batches/{id}/cancel）")
    .action(async (batchId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/campaigns/batches/${batchId}/cancel`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  campaigns
    .command("my-summary")
    .description("当前用户可见范围的当日发布统计（GET /api/campaigns/my-summary）")
    .option("--date <YYYY-MM-DD>", "统计日期，默认东八区今天")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/campaigns/my-summary", {
          query: compactObj({ date: opts.date }),
        }),
        cmd,
      );
    });

  campaigns
    .command("daily-summary-preview")
    .description("预览全站每日发布总结（需管理员，GET /api/campaigns/daily-summary/preview）")
    .option("--date <YYYY-MM-DD>", "统计日期")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/campaigns/daily-summary/preview", {
          query: compactObj({ date: opts.date }),
        }),
        cmd,
      );
    });

  campaigns
    .command("daily-summary-send")
    .description("手动推送每日发布总结到飞书（需管理员，POST /api/campaigns/daily-summary/send）")
    .option("--date <YYYY-MM-DD>", "统计日期")
    .option("--mark-sent", "标记今日已推送")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/campaigns/daily-summary/send", {
          body: compactObj({ date: opts.date, mark_sent: Boolean(opts.markSent) }),
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
