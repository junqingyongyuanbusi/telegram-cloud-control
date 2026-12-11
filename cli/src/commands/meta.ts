import { Command } from "commander";
import { attachFileToForm, CliError, ExitCode } from "../client.js";
import {
  collect,
  compactObj,
  createClient,
  emit,
  parseJsonInput,
  parseNumber,
} from "../utils.js";

function parseKeyValues(pairs: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const item of pairs) {
    const idx = item.indexOf("=");
    if (idx <= 0) {
      throw new CliError(`参数格式应为 key=value：${item}`, ExitCode.USAGE);
    }
    out[item.slice(0, idx).trim()] = item.slice(idx + 1);
  }
  return out;
}

export function registerMetaCommands(program: Command): void {
  program
    .command("schema [keyword]")
    .description("按关键词 / 模块标签查询后端接口与参数 Schema（GET /api/cli/schema）")
    .option("--tag <tag>", "按路由模块过滤，如 campaigns / accounts / group-intel / materials")
    .option("--method <method>", "按 HTTP 方法过滤：GET | POST | PATCH | DELETE")
    .option("--detail", "展开请求参数与 Body JSON Schema")
    .option("--limit <n>", "最大返回条数", "60")
    .action(async (keyword: string | undefined, opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/cli/schema", {
          query: compactObj({
            q: keyword,
            tag: opts.tag,
            method: opts.method,
            include_schema: opts.detail ? true : undefined,
            limit: parseNumber(opts.limit),
          }),
        }),
        cmd,
      );
    });

  program
    .command("api <method> <path>")
    .description("通用受权直调任意后端 API（支持新增接口零滞后调用）")
    .option("-q, --query <k=v>", "Query 参数（可重复）", collect, [])
    .option("-d, --data <json>", "JSON Body 字符串或 @file.json")
    .option("-j, --json-file <file>", "从 JSON 文件读取 Body")
    .option("-F, --field <k=v>", "multipart 表单字段（值以 @开头表示上传文件，可重复）", collect, [])
    .option("-o, --output <file>", "下载二进制/CSV 响应到本地文件（传 - 输出 stdout）")
    .option("--no-auth", "不带 Authorization 头")
    .action(async (method: string, apiPath: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const query = parseKeyValues(opts.query || []);

      if (opts.output) {
        const res = await client.download(apiPath, {
          query,
          outFile: opts.output,
          auth: opts.auth !== false,
        });
        if (opts.output !== "-") emit(res, cmd);
        return;
      }

      let form: FormData | undefined;
      if (opts.field?.length) {
        form = new FormData();
        for (const item of opts.field as string[]) {
          const idx = item.indexOf("=");
          if (idx <= 0) throw new CliError(`表单项格式应为 key=value 或 key=@file：${item}`, ExitCode.USAGE);
          const k = item.slice(0, idx).trim();
          const v = item.slice(idx + 1);
          if (v.startsWith("@")) {
            attachFileToForm(form, k, v.slice(1));
          } else {
            form.append(k, v);
          }
        }
      }

      const hasJson = Boolean(opts.data || opts.jsonFile);
      const body = hasJson ? parseJsonInput(opts.data, opts.jsonFile) : undefined;
      emit(
        await client.request(method, apiPath, {
          query,
          body,
          form,
          auth: opts.auth !== false,
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
