import fs from "node:fs";
import path from "node:path";
import { Command } from "commander";
import { resolveAuth } from "./config.js";
import { CliError, ExitCode, TgccClient } from "./client.js";
import { OutputOptions, printResult } from "./output.js";

export interface GlobalOptions extends OutputOptions {
  url?: string;
  key?: string;
  profile?: string;
  timeout?: string;
  verbose?: boolean;
  dryRun?: boolean;
}

export function getGlobalOpts(cmd: Command): GlobalOptions {
  return cmd.optsWithGlobals<GlobalOptions>();
}

export function createClient(cmd: Command): { client: TgccClient; globals: GlobalOptions } {
  const globals = getGlobalOpts(cmd);
  const auth = resolveAuth({
    url: globals.url,
    key: globals.key,
    profile: globals.profile,
  });
  const timeoutSec = globals.timeout ? Number(globals.timeout) : 60;
  const timeoutMs = Number.isFinite(timeoutSec) && timeoutSec > 0 ? timeoutSec * 1000 : 60_000;
  return {
    client: new TgccClient(auth, { timeoutMs, verbose: globals.verbose }),
    globals,
  };
}

export function emit(data: unknown, cmd: Command): void {
  const globals = getGlobalOpts(cmd);
  printResult(data, globals);
}

export function parseCsv(raw?: string | string[]): string[] | undefined {
  if (!raw) return undefined;
  const parts = Array.isArray(raw) ? raw : [raw];
  const out: string[] = [];
  for (const part of parts) {
    for (const token of part.split(/[,\n]/)) {
      const trimmed = token.trim();
      if (trimmed) out.push(trimmed);
    }
  }
  return out.length ? out : undefined;
}

export function parseJsonInput(raw?: string, filePath?: string): Record<string, unknown> {
  let text = "";
  if (filePath) {
    const abs = path.resolve(filePath);
    if (!fs.existsSync(abs)) {
      throw new CliError(`JSON 文件不存在：${abs}`, ExitCode.USAGE);
    }
    text = fs.readFileSync(abs, "utf8");
  } else if (raw) {
    if (raw.startsWith("@")) {
      const abs = path.resolve(raw.slice(1));
      if (!fs.existsSync(abs)) {
        throw new CliError(`JSON 文件不存在：${abs}`, ExitCode.USAGE);
      }
      text = fs.readFileSync(abs, "utf8");
    } else {
      text = raw;
    }
  } else {
    return {};
  }
  try {
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("根节点必须是 JSON 对象");
    }
    return parsed as Record<string, unknown>;
  } catch (err) {
    throw new CliError(`JSON 解析失败：${(err as Error).message}`, ExitCode.USAGE);
  }
}

export function parseNumber(raw?: string): number | undefined {
  if (raw === undefined || raw === null || raw === "") return undefined;
  const num = Number(raw);
  if (!Number.isFinite(num)) {
    throw new CliError(`非法数字参数：${raw}`, ExitCode.USAGE);
  }
  return num;
}

export function parseBool(raw?: string | boolean): boolean | undefined {
  if (raw === undefined || raw === null) return undefined;
  if (typeof raw === "boolean") return raw;
  const lower = raw.trim().toLowerCase();
  if (["1", "true", "yes", "on"].includes(lower)) return true;
  if (["0", "false", "no", "off"].includes(lower)) return false;
  throw new CliError(`非法布尔参数：${raw}（应为 true/false）`, ExitCode.USAGE);
}

export function compactObj(obj: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined) out[k] = v;
  }
  return out;
}

export function buildScopePayload(opts: {
  scope?: string;
  accountIds?: string;
  groupId?: string;
  status?: string;
  all?: boolean;
}): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  const ids = parseCsv(opts.accountIds);
  if (ids?.length) {
    payload.account_ids = ids;
  }
  if (opts.all) {
    payload.scope = "all";
  } else if (opts.groupId) {
    payload.scope = `group:${opts.groupId}`;
  } else if (opts.scope) {
    payload.scope = opts.scope;
  } else if (!ids?.length) {
    payload.scope = "all";
  }
  if (opts.status) payload.status = opts.status;
  return payload;
}

export function collect(value: string, previous: string[]): string[] {
  return previous.concat([value]);
}

export async function sleep(ms: number): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, ms));
}
