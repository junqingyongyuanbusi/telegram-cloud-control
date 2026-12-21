import fs from "node:fs";
import path from "node:path";
import { ResolvedAuth } from "./config.js";

export enum ExitCode {
  OK = 0,
  ERROR = 1,
  USAGE = 2,
  AUTH = 3,
  NOT_FOUND = 4,
  SERVER = 5,
}

export class CliError extends Error {
  readonly code: ExitCode;
  readonly status?: number;
  readonly detail?: unknown;

  constructor(message: string, code: ExitCode = ExitCode.ERROR, status?: number, detail?: unknown) {
    super(message);
    this.name = "CliError";
    this.code = code;
    this.status = status;
    this.detail = detail;
  }
}

export interface RequestOptions {
  query?: Record<string, unknown>;
  body?: unknown;
  form?: FormData;
  auth?: boolean;
  timeoutMs?: number;
  rawPath?: boolean;
  dryRun?: boolean;
}

export interface DownloadResult {
  saved_to?: string;
  filename: string;
  content_type: string;
  bytes: number;
  headers: Record<string, string>;
}

export class TgccClient {
  readonly auth: ResolvedAuth;
  readonly timeoutMs: number;
  readonly verbose: boolean;

  constructor(auth: ResolvedAuth, opts: { timeoutMs?: number; verbose?: boolean } = {}) {
    this.auth = auth;
    this.timeoutMs = opts.timeoutMs ?? 60_000;
    this.verbose = Boolean(opts.verbose);
  }

  buildUrl(apiPath: string, query?: Record<string, unknown>, rawPath = false): string {
    let normalized = apiPath.startsWith("/") ? apiPath : `/${apiPath}`;
    if (!rawPath && !normalized.startsWith("/api/") && normalized !== "/health" && normalized !== "/ready") {
      normalized = `/api${normalized}`;
    }
    const url = new URL(`${this.auth.url}${normalized}`);
    if (query) {
      for (const [key, value] of Object.entries(query)) {
        if (value === undefined || value === null || value === "") continue;
        if (Array.isArray(value)) {
          for (const item of value) {
            if (item !== undefined && item !== null && item !== "") {
              url.searchParams.append(key, String(item));
            }
          }
        } else {
          url.searchParams.set(key, String(value));
        }
      }
    }
    return url.toString();
  }

  private buildHeaders(requireAuth: boolean, hasJsonBody: boolean): Record<string, string> {
    const headers: Record<string, string> = {
      Accept: "application/json, text/csv, application/octet-stream, */*",
      "User-Agent": "tgcc-cli/0.7.0",
    };
    if (hasJsonBody) {
      headers["Content-Type"] = "application/json";
    }
    if (requireAuth) {
      if (!this.auth.token) {
        throw new CliError(
          "未配置 API Key 或登录令牌：请设置环境变量 TGCC_API_KEY，或执行 `tgcc auth:login --url <地址> --key <tgcc_...>`",
          ExitCode.AUTH,
        );
      }
      headers.Authorization = `Bearer ${this.auth.token}`;
    }
    return headers;
  }

  async request<T = unknown>(method: string, apiPath: string, opts: RequestOptions = {}): Promise<T> {
    const upper = method.toUpperCase();
    const url = this.buildUrl(apiPath, opts.query, opts.rawPath);
    const requireAuth = opts.auth !== false;

    if (opts.dryRun) {
      return {
        dry_run: true,
        method: upper,
        url,
        body: opts.body ?? (opts.form ? "<multipart/form-data>" : undefined),
      } as T;
    }

    const hasJson = opts.body !== undefined && !opts.form;
    const headers = this.buildHeaders(requireAuth, hasJson);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? this.timeoutMs);

    if (this.verbose) {
      process.stderr.write(`[tgcc] ${upper} ${url}\n`);
    }

    try {
      const res = await fetch(url, {
        method: upper,
        headers,
        body: opts.form ? opts.form : hasJson ? JSON.stringify(opts.body) : undefined,
        signal: controller.signal,
      });

      const contentType = res.headers.get("content-type") || "";
      let parsed: unknown;
      if (contentType.includes("application/json")) {
        parsed = await res.json().catch(() => null);
      } else {
        parsed = await res.text();
      }

      if (!res.ok) {
        throw this.toCliError(res.status, parsed, upper, url);
      }
      return parsed as T;
    } catch (err) {
      if (err instanceof CliError) throw err;
      if ((err as Error)?.name === "AbortError") {
        throw new CliError(`请求超时（>${opts.timeoutMs ?? this.timeoutMs}ms）：${upper} ${url}`, ExitCode.SERVER);
      }
      throw new CliError(`网络请求失败：${(err as Error)?.message || String(err)}`, ExitCode.SERVER);
    } finally {
      clearTimeout(timer);
    }
  }

  async download(
    apiPath: string,
    opts: {
      method?: "GET" | "POST";
      query?: Record<string, unknown>;
      body?: unknown;
      outFile?: string;
      auth?: boolean;
      timeoutMs?: number;
      dryRun?: boolean;
    } = {},
  ): Promise<DownloadResult> {
    const method = (opts.method || "GET").toUpperCase();
    const url = this.buildUrl(apiPath, opts.query);
    if (opts.dryRun) {
      return {
        filename: opts.outFile || "download.bin",
        content_type: "application/octet-stream",
        bytes: 0,
        headers: {},
        ...(opts.outFile ? { saved_to: opts.outFile } : {}),
        ...({ dry_run: true, method, url, body: opts.body } as Record<string, unknown>),
      };
    }

    const hasJson = opts.body !== undefined;
    const headers = this.buildHeaders(opts.auth !== false, hasJson);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), opts.timeoutMs ?? Math.max(this.timeoutMs, 120_000));

    if (this.verbose) {
      process.stderr.write(`[tgcc] ${method} (download) ${url}\n`);
    }

    try {
      const res = await fetch(url, {
        method,
        headers,
        body: hasJson ? JSON.stringify(opts.body) : undefined,
        signal: controller.signal,
      });
      const contentType = res.headers.get("content-type") || "application/octet-stream";
      if (!res.ok) {
        const errPayload = contentType.includes("application/json")
          ? await res.json().catch(() => null)
          : await res.text();
        throw this.toCliError(res.status, errPayload, method, url);
      }
      const buf = Buffer.from(await res.arrayBuffer());
      const disposition = res.headers.get("content-disposition") || "";
      const nameMatch = disposition.match(/filename\*?=(?:UTF-8''|")?([^";\n]+)/i);
      const filename = nameMatch ? decodeURIComponent(nameMatch[1].replace(/"$/g, "")) : "download.bin";

      const metaHeaders: Record<string, string> = {};
      for (const h of ["x-export-total", "x-export-truncated", "content-disposition"]) {
        const v = res.headers.get(h);
        if (v) metaHeaders[h] = v;
      }

      if (opts.outFile && opts.outFile !== "-") {
        const target = path.resolve(opts.outFile);
        fs.mkdirSync(path.dirname(target), { recursive: true });
        fs.writeFileSync(target, buf);
        return {
          saved_to: target,
          filename,
          content_type: contentType,
          bytes: buf.byteLength,
          headers: metaHeaders,
        };
      }

      process.stdout.write(buf);
      return {
        filename,
        content_type: contentType,
        bytes: buf.byteLength,
        headers: metaHeaders,
      };
    } catch (err) {
      if (err instanceof CliError) throw err;
      throw new CliError(`下载失败：${(err as Error)?.message || String(err)}`, ExitCode.SERVER);
    } finally {
      clearTimeout(timer);
    }
  }

  private toCliError(status: number, payload: unknown, method: string, url: string): CliError {
    let detailMsg = "";
    if (payload && typeof payload === "object" && "detail" in payload) {
      const rawDetail = (payload as { detail: unknown }).detail;
      detailMsg = typeof rawDetail === "string" ? rawDetail : JSON.stringify(rawDetail);
    } else if (typeof payload === "string" && payload.trim()) {
      detailMsg = payload.trim().slice(0, 400);
    } else {
      detailMsg = `HTTP ${status}`;
    }

    if (status === 401 || status === 403) {
      return new CliError(`鉴权/权限错误 (${status}): ${detailMsg}`, ExitCode.AUTH, status, payload);
    }
    if (status === 404) {
      return new CliError(`资源不存在 (404): ${detailMsg}`, ExitCode.NOT_FOUND, status, payload);
    }
    if (status === 400 || status === 422) {
      return new CliError(`参数错误 (${status}): ${detailMsg}`, ExitCode.USAGE, status, payload);
    }
    return new CliError(`请求失败 (${status}) ${method} ${url}: ${detailMsg}`, ExitCode.SERVER, status, payload);
  }
}

export function attachFileToForm(form: FormData, fieldName: string, filePath: string): void {
  const abs = path.resolve(filePath);
  if (!fs.existsSync(abs) || !fs.statSync(abs).isFile()) {
    throw new CliError(`本地文件不存在：${abs}`, ExitCode.USAGE);
  }
  const bytes = fs.readFileSync(abs);
  const blob = new Blob([bytes]);
  form.append(fieldName, blob, path.basename(abs));
}
