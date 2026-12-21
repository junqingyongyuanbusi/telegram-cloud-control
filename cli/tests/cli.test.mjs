import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { buildProgram, normalizeArgv } from "../dist/app.js";
import { CliError, ExitCode, TgccClient } from "../dist/client.js";
import { loadConfig, resolveAuth, saveConfig } from "../dist/config.js";
import { installSkillToTargets } from "../dist/commands/skill.js";

test("normalizeArgv expands Postiz-style colon subcommands without corrupting URLs or timestamps", () => {
  assert.deepEqual(
    normalizeArgv(["node", "tgcc", "auth:status"]),
    ["node", "tgcc", "auth", "status"],
  );
  assert.deepEqual(
    normalizeArgv(["node", "tgcc", "--url", "https://tgcc.nexory.top", "accounts:bulk:check", "--all"]),
    ["node", "tgcc", "--url", "https://tgcc.nexory.top", "accounts", "bulk", "check", "--all"],
  );
  assert.deepEqual(
    normalizeArgv([
      "node",
      "tgcc",
      "schedules:create",
      "--run-at",
      "2026-12-15T10:00:00+08:00",
    ]),
    [
      "node",
      "tgcc",
      "schedules",
      "create",
      "--run-at",
      "2026-12-15T10:00:00+08:00",
    ],
  );
});

test("config precedence: flag > env > stored config", () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-cfg-"));
  const oldCfg = process.env.TGCC_CONFIG_DIR;
  const oldKey = process.env.TGCC_API_KEY;
  const oldUrl = process.env.TGCC_API_URL;
  try {
    process.env.TGCC_CONFIG_DIR = tmpDir;
    delete process.env.TGCC_API_KEY;
    delete process.env.TGCC_API_URL;

    saveConfig({
      activeProfile: "prod",
      profiles: {
        prod: { url: "https://tgcc.nexory.top", key: "tgcc_from_file_12345" },
      },
    });
    assert.equal(loadConfig().activeProfile, "prod");

    const fromFile = resolveAuth({});
    assert.equal(fromFile.url, "https://tgcc.nexory.top");
    assert.equal(fromFile.token, "tgcc_from_file_12345");
    assert.equal(fromFile.source, "config");

    process.env.TGCC_API_KEY = "tgcc_from_env_67890";
    const fromEnv = resolveAuth({});
    assert.equal(fromEnv.token, "tgcc_from_env_67890");
    assert.equal(fromEnv.source, "env");

    const fromFlag = resolveAuth({ key: "tgcc_from_flag_abcde", url: "http://127.0.0.1:8000/" });
    assert.equal(fromFlag.token, "tgcc_from_flag_abcde");
    assert.equal(fromFlag.url, "http://127.0.0.1:8000");
    assert.equal(fromFlag.source, "flag");
  } finally {
    if (oldCfg === undefined) delete process.env.TGCC_CONFIG_DIR;
    else process.env.TGCC_CONFIG_DIR = oldCfg;
    if (oldKey === undefined) delete process.env.TGCC_API_KEY;
    else process.env.TGCC_API_KEY = oldKey;
    if (oldUrl === undefined) delete process.env.TGCC_API_URL;
    else process.env.TGCC_API_URL = oldUrl;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("TgccClient sends Bearer header, maps exit codes, supports multipart upload and download", async () => {
  const calls = [];
  const origFetch = globalThis.fetch;
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-io-"));
  const sampleFile = path.join(tmpDir, "banner.png");
  fs.writeFileSync(sampleFile, Buffer.from("fake-png-bytes"));
  const outCsv = path.join(tmpDir, "tasks.csv");

  try {
    globalThis.fetch = async (url, init) => {
      calls.push({ url: String(url), method: init?.method, headers: init?.headers, body: init?.body });
      if (String(url).includes("/401")) {
        return new Response(JSON.stringify({ detail: "invalid key" }), {
          status: 401,
          headers: { "content-type": "application/json" },
        });
      }
      if (String(url).includes("/404")) {
        return new Response(JSON.stringify({ detail: "not found" }), {
          status: 404,
          headers: { "content-type": "application/json" },
        });
      }
      if (String(url).includes("/export/tasks.csv")) {
        return new Response("id,status\n1,failed\n", {
          status: 200,
          headers: {
            "content-type": "text/csv; charset=utf-8",
            "content-disposition": 'attachment; filename="tasks.csv"',
            "x-export-total": "1",
          },
        });
      }
      return new Response(JSON.stringify({ ok: true, echoed: String(url) }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    };

    const client = new TgccClient({
      profile: "test",
      url: "https://tgcc.nexory.top",
      token: "tgcc_test_token_12345",
      source: "flag",
    });

    const res = await client.request("GET", "/api/dashboard");
    assert.equal(res.ok, true);
    assert.equal(calls[0].headers.Authorization, "Bearer tgcc_test_token_12345");

    await assert.rejects(
      () => client.request("GET", "/api/401"),
      (err) => err instanceof CliError && err.code === ExitCode.AUTH,
    );
    await assert.rejects(
      () => client.request("GET", "/api/404"),
      (err) => err instanceof CliError && err.code === ExitCode.NOT_FOUND,
    );

    const dl = await client.download("/api/export/tasks.csv", { outFile: outCsv });
    assert.equal(dl.saved_to, outCsv);
    assert.equal(dl.headers["x-export-total"], "1");
    assert.equal(fs.readFileSync(outCsv, "utf8"), "id,status\n1,failed\n");

    // End-to-end command invocation: schedules:create --repeat once + --dry-run
    const captured = [];
    const origWrite = process.stdout.write.bind(process.stdout);
    process.stdout.write = (chunk) => {
      captured.push(String(chunk));
      return true;
    };
    try {
      const program = buildProgram();
      await program.parseAsync(
        normalizeArgv([
          "node",
          "tgcc",
          "--url",
          "https://tgcc.nexory.top",
          "--key",
          "tgcc_test_token_12345",
          "--dry-run",
          "--json",
          "schedules:create",
          "--name",
          "周二排期",
          "--action",
          "material_send",
          "--run-at",
          "2026-12-15T10:00:00+08:00",
          "--payload",
          '{"scope":"all","material_name":"promo","targets":["@g1"]}',
        ]),
      );
    } finally {
      process.stdout.write = origWrite;
    }

    const dryOut = JSON.parse(captured.join(""));
    assert.equal(dryOut.dry_run, true);
    assert.equal(dryOut.method, "POST");
    assert.equal(dryOut.url, "https://tgcc.nexory.top/api/campaigns/schedules");
    assert.equal(dryOut.body.repeat_kind, "once");
    assert.equal(dryOut.body.run_at, "2026-12-15T10:00:00+08:00");
    assert.equal(dryOut.body.payload.material_name, "promo");
  } finally {
    globalThis.fetch = origFetch;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("skill:install copies SKILL.md and all 5 reference playbooks", () => {
  const dest = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-skill-"));
  try {
    const installed = installSkillToTargets("all", dest);
    assert.deepEqual(installed, [dest]);
    assert.equal(fs.existsSync(path.join(dest, "SKILL.md")), true);
    for (const ref of [
      "publishing.md",
      "accounts.md",
      "group-intel.md",
      "dialogs-relays.md",
      "admin-ops.md",
    ]) {
      assert.equal(fs.existsSync(path.join(dest, "references", ref)), true);
    }
  } finally {
    fs.rmSync(dest, { recursive: true, force: true });
  }
});

test("auth:login honors trailing --url and --key without falling back to default URL", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-login-"));
  const oldCfg = process.env.TGCC_CONFIG_DIR;
  const origFetch = globalThis.fetch;
  let seenUrl = "";
  let seenAuth = "";
  try {
    process.env.TGCC_CONFIG_DIR = tmpDir;
    globalThis.fetch = async (url, init) => {
      seenUrl = String(url);
      seenAuth = init?.headers?.Authorization || "";
      return new Response(JSON.stringify({ user: { username: "admin" }, auth_via: "api_key" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    };
    const origWrite = process.stdout.write.bind(process.stdout);
    process.stdout.write = () => true;
    try {
      const program = buildProgram();
      await program.parseAsync(
        normalizeArgv([
          "node",
          "tgcc",
          "auth:login",
          "--url",
          "http://127.0.0.1:8000",
          "--key",
          "tgcc_custom_local_99999",
        ]),
      );
    } finally {
      process.stdout.write = origWrite;
    }
    assert.equal(seenUrl, "http://127.0.0.1:8000/api/auth/whoami");
    assert.equal(seenAuth, "Bearer tgcc_custom_local_99999");
    const saved = loadConfig();
    assert.equal(saved.profiles.default.url, "http://127.0.0.1:8000");
    assert.equal(saved.profiles.default.key, "tgcc_custom_local_99999");
  } finally {
    globalThis.fetch = origFetch;
    if (oldCfg === undefined) delete process.env.TGCC_CONFIG_DIR;
    else process.env.TGCC_CONFIG_DIR = oldCfg;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("export:group-profiles and group-intel:export-profiles support full, filtered, and stdout CSV exports", async () => {
  const calls = [];
  const origFetch = globalThis.fetch;
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-gp-export-"));
  const fullOut = path.join(tmpDir, "all.csv");
  const filteredOut = path.join(tmpDir, "filtered.csv");
  const csvBody = "\ufeff群名,用户名,群ID\r\nGOLD PRO TRADER,Gold_Pro_Trader,1001\r\n";

  try {
    globalThis.fetch = async (url, init) => {
      calls.push({ url: String(url), method: init?.method, headers: init?.headers });
      return new Response(csvBody, {
        status: 200,
        headers: {
          "content-type": "text/csv; charset=utf-8",
          "content-disposition": 'attachment; filename="group_profiles_20261221T090000Z.csv"',
          "x-export-total": "1",
          "x-export-truncated": "false",
        },
      });
    };

    const runCli = async (args) => {
      const captured = [];
      const origWrite = process.stdout.write.bind(process.stdout);
      process.stdout.write = (chunk) => {
        captured.push(Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk));
        return true;
      };
      try {
        const program = buildProgram();
        await program.parseAsync(
          normalizeArgv([
            "node",
            "tgcc",
            "--url",
            "https://tgcc.nexory.top",
            "--key",
            "tgcc_test_token_12345",
            ...args,
          ]),
        );
      } finally {
        process.stdout.write = origWrite;
      }
      return captured.join("");
    };

    // 1. 全量导出（无筛选参数）
    const out1 = await runCli(["--json", "export:group-profiles", "-o", fullOut]);
    const meta1 = JSON.parse(out1);
    assert.equal(calls[0].url, "https://tgcc.nexory.top/api/export/group-profiles.csv");
    assert.equal(meta1.saved_to, fullOut);
    assert.equal(meta1.headers["x-export-total"], "1");
    assert.equal(fs.readFileSync(fullOut, "utf8"), csvBody);

    // 2. 筛选导出（group-intel:export-profiles 携带完整条件）
    await runCli([
      "--json",
      "group-intel:export-profiles",
      "-q",
      "forex",
      "--kind",
      "megagroup",
      "--lang",
      "en",
      "--country",
      "US",
      "--min-members",
      "500",
      "--speakable",
      "--public-only",
      "--sort",
      "member_count",
      "--order",
      "desc",
      "-o",
      filteredOut,
    ]);
    const filteredUrl = new URL(calls[1].url);
    assert.equal(filteredUrl.pathname, "/api/export/group-profiles.csv");
    assert.equal(filteredUrl.searchParams.get("q"), "forex");
    assert.equal(filteredUrl.searchParams.get("kind"), "megagroup");
    assert.equal(filteredUrl.searchParams.get("language"), "en");
    assert.equal(filteredUrl.searchParams.get("country"), "US");
    assert.equal(filteredUrl.searchParams.get("min_members"), "500");
    assert.equal(filteredUrl.searchParams.get("speakable"), "true");
    assert.equal(filteredUrl.searchParams.get("public_only"), "true");
    assert.equal(filteredUrl.searchParams.get("sort"), "member_count");
    assert.equal(filteredUrl.searchParams.get("order"), "desc");
    assert.equal(fs.readFileSync(filteredOut, "utf8"), csvBody);

    // 3. stdout 管道导出（-o -）直接输出 CSV 正文
    const stdoutCsv = await runCli(["export:group-profiles", "--lang", "vi", "-o", "-"]);
    assert.equal(stdoutCsv, csvBody);
    const stdoutUrl = new URL(calls[2].url);
    assert.equal(stdoutUrl.searchParams.get("language"), "vi");
  } finally {
    globalThis.fetch = origFetch;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("export:private-chats, dialogs:export-private, and dialogs:sync-batch support preview, CSV/ZIP POST export, and batch sync", async () => {
  const calls = [];
  const origFetch = globalThis.fetch;
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "tgcc-private-export-"));
  const contactsOut = path.join(tmpDir, "contacts.csv");
  const zipOut = path.join(tmpDir, "chats.zip");
  const csvBody = "\ufeff对方@username,对方TG ID,系统账号ID\r\n@alice_fx,555666777,acc-1\r\n";

  try {
    globalThis.fetch = async (url, init) => {
      const parsedBody = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ url: String(url), method: init?.method, body: parsedBody });
      if (String(url).endsWith("/api/export/private-dialogs/preview")) {
        return new Response(
          JSON.stringify({
            dialog_count: 2,
            with_username_count: 1,
            message_count: 18,
            unsynced_user_dialog_count: 1,
            unsynced_user_dialog_ids: ["d-2"],
            bot_dialog_count: 0,
            truncated: false,
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (String(url).endsWith("/api/dialogs/sync/batch")) {
        return new Response(
          JSON.stringify({ ok: true, queued: 2, skipped_bot: 0, skipped_other: 0, task_ids: ["t1", "t2"], message: "ok" }),
          { status: 200, headers: { "content-type": "application/json" } },
        );
      }
      if (parsedBody?.mode === "messages_zip") {
        return new Response(Buffer.from("PK-FAKE-ZIP"), {
          status: 200,
          headers: {
            "content-type": "application/zip",
            "content-disposition": 'attachment; filename="private_chats_20261221T093000Z.zip"',
            "x-export-total": "18",
            "x-export-truncated": "false",
          },
        });
      }
      return new Response(csvBody, {
        status: 200,
        headers: {
          "content-type": "text/csv; charset=utf-8",
          "content-disposition": 'attachment; filename="private_contacts_20261221T093000Z.csv"',
          "x-export-total": "2",
          "x-export-truncated": "false",
        },
      });
    };

    const runCli = async (args) => {
      const captured = [];
      const origWrite = process.stdout.write.bind(process.stdout);
      process.stdout.write = (chunk) => {
        captured.push(Buffer.isBuffer(chunk) ? chunk.toString("utf8") : String(chunk));
        return true;
      };
      try {
        const program = buildProgram();
        await program.parseAsync(
          normalizeArgv([
            "node",
            "tgcc",
            "--url",
            "https://tgcc.nexory.top",
            "--key",
            "tgcc_test_token_12345",
            ...args,
          ]),
        );
      } finally {
        process.stdout.write = origWrite;
      }
      return captured.join("");
    };

    // 1. 预览统计
    const previewRaw = await runCli([
      "--json",
      "export:private-chats",
      "--preview",
      "--dialog-ids",
      "d-1,d-2",
      "--only-with-username",
    ]);
    const previewJson = JSON.parse(previewRaw);
    assert.equal(calls[0].method, "POST");
    assert.equal(calls[0].url, "https://tgcc.nexory.top/api/export/private-dialogs/preview");
    assert.deepEqual(calls[0].body, { dialog_ids: ["d-1", "d-2"], only_with_username: true });
    assert.equal(previewJson.dialog_count, 2);

    // 2. 对象清单 CSV 导出
    const contactsMeta = JSON.parse(
      await runCli([
        "--json",
        "export:private-chats",
        "--mode",
        "contacts",
        "--dialog-ids",
        "d-1,d-2",
        "-o",
        contactsOut,
      ]),
    );
    assert.equal(calls[1].method, "POST");
    assert.equal(calls[1].url, "https://tgcc.nexory.top/api/export/private-dialogs");
    assert.equal(calls[1].body.mode, "contacts_csv");
    assert.deepEqual(calls[1].body.dialog_ids, ["d-1", "d-2"]);
    assert.equal(contactsMeta.saved_to, contactsOut);
    assert.equal(fs.readFileSync(contactsOut, "utf8"), csvBody);

    // 3. dialogs:export-private ZIP 导出（带时间范围）
    const zipMeta = JSON.parse(
      await runCli([
        "--json",
        "dialogs:export-private",
        "--mode",
        "zip",
        "--from",
        "2026-12-01T00:00:00Z",
        "--to",
        "2026-12-21T00:00:00Z",
        "-o",
        zipOut,
      ]),
    );
    assert.equal(calls[2].body.mode, "messages_zip");
    assert.equal(calls[2].body.from, "2026-12-01T00:00:00Z");
    assert.equal(calls[2].body.to, "2026-12-21T00:00:00Z");
    assert.equal(zipMeta.saved_to, zipOut);
    assert.equal(fs.readFileSync(zipOut, "utf8"), "PK-FAKE-ZIP");

    // 4. 批量同步历史
    const syncRes = JSON.parse(
      await runCli(["--json", "dialogs:sync-batch", "--dialog-ids", "d-1,d-2", "--limit", "80"]),
    );
    assert.equal(calls[3].url, "https://tgcc.nexory.top/api/dialogs/sync/batch");
    assert.deepEqual(calls[3].body, { dialog_ids: ["d-1", "d-2"], limit: 80 });
    assert.equal(syncRes.queued, 2);

    // 5. 非法导出模式返回 USAGE 错误
    await assert.rejects(
      () => runCli(["export:private-chats", "--mode", "invalid_mode"]),
      (err) => err instanceof CliError && err.code === ExitCode.USAGE,
    );
  } finally {
    globalThis.fetch = origFetch;
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
