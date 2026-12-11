import { Command } from "commander";
import { compactObj, createClient, emit, parseCsv, parseJsonInput, parseNumber } from "../utils.js";

export function registerNetworkCommands(program: Command): void {
  const proxies = program.command("proxies").description("代理出口管理（SOCKS5 / HTTP）");

  proxies
    .command("list")
    .description("代理列表（GET /api/proxies）")
    .action(async (_opts, cmd) => {
      const { client } = createClient(cmd);
      emit(await client.request("GET", "/api/proxies"), cmd);
    });

  proxies
    .command("create")
    .description("新建代理（POST /api/proxies）")
    .option("-n, --name <name>", "代理名称")
    .option("--scheme <scheme>", "socks5 | socks4 | http", "socks5")
    .option("--host <host>", "主机")
    .option("--port <port>", "端口")
    .option("--username <user>", "认证用户名")
    .option("--password <pwd>", "认证密码")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.scheme ? { scheme: opts.scheme } : {}),
        ...(opts.host ? { host: opts.host } : {}),
        ...(opts.port ? { port: parseNumber(opts.port) } : {}),
        ...(opts.username ? { username: opts.username } : {}),
        ...(opts.password ? { password: opts.password } : {}),
      });
      emit(await client.request("POST", "/api/proxies", { body, dryRun: globals.dryRun }), cmd);
    });

  proxies
    .command("update <proxyId>")
    .description("修改代理（PATCH /api/proxies/{id}）")
    .option("-n, --name <name>", "名称")
    .option("--host <host>", "主机")
    .option("--port <port>", "端口")
    .option("-d, --data <json>", "原始 JSON")
    .action(async (proxyId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      const body = compactObj({
        ...parseJsonInput(opts.data),
        ...(opts.name ? { name: opts.name } : {}),
        ...(opts.host ? { host: opts.host } : {}),
        ...(opts.port ? { port: parseNumber(opts.port) } : {}),
      });
      emit(
        await client.request("PATCH", `/api/proxies/${proxyId}`, { body, dryRun: globals.dryRun }),
        cmd,
      );
    });

  proxies
    .command("delete <proxyId>")
    .description("删除代理（DELETE /api/proxies/{id}）")
    .action(async (proxyId: string, _opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("DELETE", `/api/proxies/${proxyId}`, { dryRun: globals.dryRun }),
        cmd,
      );
    });

  proxies
    .command("bind-accounts <proxyId>")
    .description("将账号绑定到该代理（POST /api/proxies/{id}/accounts）")
    .requiredOption("--account-ids <ids>", "账号 ID（逗号分隔）")
    .action(async (proxyId: string, opts, cmd) => {
      const { client, globals } = createClient(cmd);
      emit(
        await client.request("POST", `/api/proxies/${proxyId}/accounts`, {
          body: { account_ids: parseCsv(opts.accountIds) || [] },
          dryRun: globals.dryRun,
        }),
        cmd,
      );
    });
}
