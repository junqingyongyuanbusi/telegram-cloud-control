import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { Command } from "commander";
import { CliError, ExitCode } from "../client.js";
import { emit } from "../utils.js";

export function resolveBundledSkillDir(): string {
  const currentDir = path.dirname(fileURLToPath(import.meta.url));
  // dist/commands/skill.js -> ../../skills/tgcc
  const candidates = [
    path.resolve(currentDir, "../../skills/tgcc"),
    path.resolve(currentDir, "../../../skills/tgcc"),
  ];
  for (const dir of candidates) {
    if (fs.existsSync(path.join(dir, "SKILL.md"))) {
      return dir;
    }
  }
  throw new CliError("未找到内置 skills/tgcc/SKILL.md，请重新安装或构建 tgcc-cli", ExitCode.NOT_FOUND);
}

function copyDirRecursive(src: string, dest: string): void {
  fs.mkdirSync(dest, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const srcPath = path.join(src, entry.name);
    const destPath = path.join(dest, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(srcPath, destPath);
    } else {
      fs.copyFileSync(srcPath, destPath);
    }
  }
}

export function installSkillToTargets(target: string, customDir?: string): string[] {
  const srcDir = resolveBundledSkillDir();
  const home = os.homedir();
  const dests: string[] = [];

  if (customDir) {
    dests.push(path.resolve(customDir));
  } else {
    const normalized = (target || "all").toLowerCase();
    const map: Record<string, string[]> = {
      agents: [path.join(home, ".agents", "skills", "tgcc")],
      claude: [path.join(home, ".claude", "skills", "tgcc")],
      cursor: [path.join(home, ".cursor", "skills", "tgcc")],
      all: [
        path.join(home, ".agents", "skills", "tgcc"),
        path.join(home, ".claude", "skills", "tgcc"),
      ],
    };
    const chosen = map[normalized];
    if (!chosen) {
      throw new CliError(`不支持的 --target：${target}（可选：all | agents | claude | cursor）`, ExitCode.USAGE);
    }
    dests.push(...chosen);
  }

  for (const dest of dests) {
    copyDirRecursive(srcDir, dest);
  }
  return dests;
}

export function registerSkillCommands(program: Command): void {
  const skill = program.command("skill").description("为 AI 助手安装内置 tgcc Skill（无需公开 GitHub 仓库）");

  skill
    .command("install")
    .description("把内置 SKILL.md 与模块参考安装到 ~/.agents/skills/tgcc 和 ~/.claude/skills/tgcc")
    .option("--target <target>", "安装目标：all | agents | claude | cursor", "all")
    .option("--dir <path>", "安装到指定自定义目录")
    .action((opts, cmd) => {
      const installed = installSkillToTargets(opts.target, opts.dir);
      emit(
        {
          ok: true,
          source: resolveBundledSkillDir(),
          installed_to: installed,
        },
        cmd,
      );
    });

  skill
    .command("path")
    .description("显示内置 Skill 目录路径")
    .action((_opts, cmd) => {
      const dir = resolveBundledSkillDir();
      emit({ path: dir, skill_md: path.join(dir, "SKILL.md") }, cmd);
    });
}
