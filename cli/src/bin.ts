#!/usr/bin/env node
import { buildProgram, normalizeArgv } from "./app.js";
import { CliError, ExitCode } from "./client.js";

async function main(): Promise<void> {
  const program = buildProgram();
  const argv = normalizeArgv(process.argv);
  await program.parseAsync(argv);
}

main().catch((err: unknown) => {
  if (err instanceof CliError) {
    const payload = {
      ok: false,
      error: err.message,
      exit_code: err.code,
      ...(err.status ? { status: err.status } : {}),
    };
    process.stderr.write(`${JSON.stringify(payload)}\n`);
    process.exit(err.code);
  }
  const msg = err instanceof Error ? err.message : String(err);
  process.stderr.write(`${JSON.stringify({ ok: false, error: msg, exit_code: ExitCode.ERROR })}\n`);
  process.exit(ExitCode.ERROR);
});
