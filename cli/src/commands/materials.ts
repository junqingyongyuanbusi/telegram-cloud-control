import fs from "node:fs";
import path from "node:path";
import { Command } from "commander";
import { attachFileToForm, CliError, ExitCode } from "../client.js";
import { compactObj, createClient, emit, parseNumber } from "../utils.js";

async function runUpload(
  filePath: string,
  opts: { name?: string; caption?: string },
  cmd: Command,
): Promise<void> {
  const { client, globals } = createClient(cmd);
  const form = new FormData();
  attachFileToForm(form, "file", filePath);
  if (opts.name) form.append("name", opts.name);
  if (opts.caption) form.append("caption", opts.caption);
  emit(
    await client.request("POST", "/api/materials/upload", {
      form,
      dryRun: globals.dryRun,
    }),
    cmd,
  );
}

export function registerMaterialCommands(program: Command): void {
  // Postiz 风格顶层快捷别名：tgcc upload ./promo.png --name ...
  program
    .command("upload <file>")
    .description("快捷上传媒体素材（等价于 tgcc materials upload）")
    .option("-n, --name <name>", "素材池名称（留空默认取文件名）")
    .option("-c, --caption <text>", "随媒体发送的配文")
    .action(async (file: string, opts, cmd) => {
      await runUpload(file, opts, cmd);
    });

  const materials = program.command("materials").description("素材库：文字/媒体素材与同名轮发池");

  materials
    .command("list")
    .description("素材列表（GET /api/materials）")
    .option("--kind <kind>", "类型：text | photo | video | document")
    .option("-q, --query <q>", "按名称模糊搜索")
    .option("--page <n>", "页码", "1")
    .option("--page-size <n>", "每页条数", "20")
    .option("--sort <field>", "排序字段：created_at | name | seq")
    .option("--order <dir>", "排序方向：asc | desc")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/materials", {
          query: compactObj({
            kind: opts.kind,
            q: opts.query,
            page: parseNumber(opts.page),
            page_size: parseNumber(opts.pageSize),
            sort: opts.sort,
            order: opts.order,
          }),
        }),
        cmd,
      );
    });

  materials
    .command("pools")
    .description("按名称分组的素材池（GET /api/materials/name-groups）")
    .option("--kind <kind>", "类型过滤")
    .option("-q, --query <q>", "按名称过滤")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      emit(
        await client.request("GET", "/api/materials/name-groups", {
          query: compactObj({ kind: opts.kind, q: opts.query }),
        }),
        cmd,
      );
    });

  materials
    .command("get <materialId>")
    .description("素材详情（GET /api/materials/{id}）")
    .action(async (materialId: string, _opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", `/api/materials/${materialId}`), cmd);
    });

  materials
    .command("download <materialId>")
    .description("下载媒体素材文件（GET /api/materials/{id}?download=true）")
    .option("-o, --output <file>", "保存到本地文件路径（传 - 输出到 stdout）")
    .action(async (materialId: string, opts, cmd) => {
      const { client } = createClient(cmd);
      const res = await client.download(`/api/materials/${materialId}`, {
        query: { download: true },
        outFile: opts.output || `./material_${materialId.slice(0, 8)}`,
      });
      if (opts.output !== "-") emit(res, cmd);
    });

  materials
    .command("create")
    .description("新建文字素材（POST /api/materials）")
    .requiredOption("-n, --name <name>", "素材名（同名可组成轮发池）")
    .option("-t, --text <text>", "正文内容")
    .option("--text-file <file>", "从文本文件读取正文")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      let text = opts.text as string | undefined;
      if (!text && opts.textFile) {
        const abs = path.resolve(opts.textFile);
        if (!fs.existsSync(abs)) throw new CliError(`文件不存在：${abs}`, ExitCode.USAGE);
        text = fs.readFileSync(abs, "utf8");
      }
      if (!text?.trim()) {
        throw new CliError("请提供 --text 或 --text-file", ExitCode.USAGE);
      }
      emit(
        await client.request("POST", "/api/materials", {
          body: { name: opts.name, kind: "text", text },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  materials
    .command("import")
    .description("粘贴批量导入文字素材（POST /api/materials/import）")
    .option("--content <text>", "粘贴文本内容")
    .option("-f, --file <path>", "从文本文件导入")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      let content = opts.content as string | undefined;
      if (!content && opts.file) {
        const abs = path.resolve(opts.file);
        if (!fs.existsSync(abs)) throw new CliError(`文件不存在：${abs}`, ExitCode.USAGE);
        content = fs.readFileSync(abs, "utf8");
      }
      if (!content?.trim()) {
        throw new CliError("请提供 --content 或 --file", ExitCode.USAGE);
      }
      emit(
        await client.request("POST", "/api/materials/import", {
          body: { content },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  materials
    .command("upload <file>")
    .description("上传图片 / 视频 / 文件素材（POST /api/materials/upload，最大 20MB）")
    .option("-n, --name <name>", "素材池名称（留空默认取文件名）")
    .option("-c, --caption <text>", "配文")
    .action(async (file: string, opts, cmd) => {
      await runUpload(file, opts, cmd);
    });

  materials
    .command("rename <materialId>")
    .description("重命名素材（PATCH /api/materials/{id}）")
    .requiredOption("-n, --name <name>", "新名称")
    .action(async (materialId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("PATCH", `/api/materials/${materialId}`, {
          body: { name: opts.name },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });

  materials
    .command("delete <materialId>")
    .description("删除素材（DELETE /api/materials/{id}）")
    .action(async (materialId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/materials/${materialId}`, {
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
