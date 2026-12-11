import { Command } from "commander";
import {
  DEFAULT_API_URL,
  getConfigPath,
  loadConfig,
  maskSecret,
  normalizeBaseUrl,
  saveConfig,
} from "../config.js";
import { CliError, ExitCode, TgccClient } from "../client.js";
import { createClient, emit, getGlobalOpts } from "../utils.js";

export function registerAuthCommands(program: Command): void {
  const auth = program.command("auth").description("登录配置、API Key 与当前身份自检");

  auth
    .command("login")
    .description("配置 API Key（使用全局 --url 与 --key）或用户名密码登录并保存到 ~/.tgcc/config.json")
    .option("-u, --username <username>", "用户名（不传 --key 时用口令换 JWT）")
    .option("-p, --password <password>", "密码")
    .option("--no-verify", "仅写入本地配置，不联网校验")
    .action(async (opts, cmd) => {
      const globals = getGlobalOpts(cmd);
      const profile = globals.profile?.trim() || process.env.TGCC_PROFILE?.trim() || "default";
      const baseUrl = normalizeBaseUrl(globals.url || process.env.TGCC_API_URL || DEFAULT_API_URL);
      let key = (globals.key || "").trim();
      let token = "";
      let username = "";

      if (!key) {
        if (!opts.username || !opts.password) {
          throw new CliError(
            "请提供 --key <tgcc_...>（推荐）或 --username <账号> --password <密码>",
            ExitCode.USAGE,
          );
        }
        const tempClient = new TgccClient({ profile, url: baseUrl, token: "", source: "flag" });
        const loginRes = await tempClient.request<{
          access_token: string;
          user?: { username?: string };
        }>("POST", "/api/auth/login", {
          auth: false,
          body: { username: opts.username, password: opts.password },
        });
        token = loginRes.access_token;
        username = loginRes.user?.username || opts.username;
      } else if (opts.verify !== false) {
        const tempClient = new TgccClient({ profile, url: baseUrl, token: key, source: "flag" });
        const who = await tempClient.request<{ user?: { username?: string } }>(
          "GET",
          "/api/auth/whoami",
        );
        username = who.user?.username || "";
      }

      const cfg = loadConfig();
      cfg.activeProfile = profile;
      cfg.profiles[profile] = {
        url: baseUrl,
        ...(key ? { key } : { token }),
        ...(username ? { username } : {}),
      };
      const savedPath = saveConfig(cfg);
      emit(
        {
          ok: true,
          profile,
          url: baseUrl,
          auth_mode: key ? "api_key" : "jwt",
          credential: maskSecret(key || token),
          username,
          config_path: savedPath,
        },
        cmd,
      );
    });

  auth
    .command("status")
    .description("校验当前令牌并输出用户、角色、认证方式与后端版本（GET /api/auth/whoami）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      const res = await client.request<Record<string, unknown>>("GET", "/api/auth/whoami");
      emit(
        {
          ...res,
          profile: client.auth.profile,
          credential_source: client.auth.source,
          credential_masked: maskSecret(client.auth.token),
        },
        cmd,
      );
    });

  auth
    .command("me")
    .description("查看当前登录用户信息（GET /api/auth/me）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/auth/me"), cmd);
    });

  auth
    .command("logout")
    .description("退出并清除当前 Profile 本地凭据")
    .option("--remote", "同时调用 POST /api/auth/logout")
    .action(async (opts, cmd) => {
      const { client } = createClient(cmd);
      if (opts.remote && client.auth.token) {
        await client.request("POST", "/api/auth/logout").catch(() => null);
      }
      const cfg = loadConfig();
      const profile = client.auth.profile;
      delete cfg.profiles[profile];
      if (cfg.activeProfile === profile) {
        cfg.activeProfile = Object.keys(cfg.profiles)[0] || "default";
      }
      saveConfig(cfg);
      emit({ ok: true, cleared_profile: profile, config_path: getConfigPath() }, cmd);
    });

  auth
    .command("profiles")
    .description("查看本地所有配置 Profile（~/.tgcc/config.json）")
    .action((_opts, cmd) => {
      const cfg = loadConfig();
      const items = Object.entries(cfg.profiles).map(([name, entry]) => ({
        profile: name,
        active: name === cfg.activeProfile,
        url: entry.url,
        username: entry.username || "",
        auth_mode: entry.key ? "api_key" : entry.token ? "jwt" : "none",
        credential: maskSecret(entry.key || entry.token || ""),
      }));
      emit({ active_profile: cfg.activeProfile, config_path: getConfigPath(), items }, cmd);
    });

  auth
    .command("use <profile>")
    .description("切换默认 Profile")
    .action((profile: string, _opts, cmd) => {
      const cfg = loadConfig();
      if (!cfg.profiles[profile]) {
        throw new CliError(`Profile 不存在：${profile}`, ExitCode.NOT_FOUND);
      }
      cfg.activeProfile = profile;
      saveConfig(cfg);
      emit({ ok: true, active_profile: profile, url: cfg.profiles[profile].url }, cmd);
    });

  const apiKey = auth.command("api-key").description("管理个人 API Key（需 JWT 登录态）");
  apiKey
    .command("get")
    .description("查看脱敏 API Key 信息（GET /api/auth/api-key）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/auth/api-key"), cmd);
    });
  apiKey
    .command("reveal")
    .description("显示完整 API Key（POST /api/auth/api-key/reveal）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("POST", "/api/auth/api-key/reveal"), cmd);
    });
  apiKey
    .command("rotate")
    .description("轮换 API Key，旧密钥立即失效（POST /api/auth/api-key/rotate）")
    .option("--no-reveal", "不返回明文")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", "/api/auth/api-key/rotate", {
          body: { reveal: opts.reveal !== false },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
