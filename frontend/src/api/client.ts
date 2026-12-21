/**
 * fetch 封装：
 * - 自动带 Authorization: Bearer <JWT>
 * - 统一中文错误提示（401 清 token 并跳登录，403/409/422/5xx 分类提示）
 * - 统一解析 {detail: "原因"}（422 的数组 detail 会拼成一句中文）
 * - GET 网络抖动自动重试一次（后端重启时页面不至于立刻报错）
 * - downloadFile：导出 CSV 的二进制通道（带文件名解析）
 */
import { notifyError, notifyWarning } from '../utils/feedback';
import { filenameFromDisposition } from '../utils/download';
import i18n from '../i18n';
import type { ExportResult } from './types';

export const TOKEN_KEY = 'tgcc_token';

export function getToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string | null): void {
  try {
    if (token) window.localStorage.setItem(TOKEN_KEY, token);
    else window.localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* localStorage 不可用时忽略 */
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly path: string;
  readonly body: unknown;

  constructor(status: number, message: string, path: string, detail = '', body: unknown = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail;
    this.path = path;
    this.body = body;
  }

  /** 网络层失败（连不上 / 超时），没有 HTTP 状态码 */
  get isNetworkError(): boolean {
    return this.status === 0;
  }

  /** 适合直接展示给值班同事的中文文案 */
  get friendlyMessage(): string {
    return this.message || messageForStatus(this.status, this.detail, this.path);
  }
}

export type QueryValue =
  | string
  | number
  | boolean
  | null
  | undefined
  | Array<string | number>;

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PATCH' | 'PUT' | 'DELETE';
  query?: Record<string, QueryValue>;
  body?: unknown;
  /** 不弹全局错误提示（页面自己展示） */
  silent?: boolean;
  /** 毫秒，默认 30s */
  timeoutMs?: number;
  signal?: AbortSignal;
  /** 401 时是否清 token 跳登录（登录接口自己关掉） */
  authRedirect?: boolean;
  /** 网络层失败的重试次数（默认 GET 重试 1 次，其它方法 0 次） */
  retries?: number;
  retryDelayMs?: number;
}

export function buildQuery(query?: Record<string, QueryValue>): string {
  if (!query) return '';
  const parts: string[] = [];
  for (const [key, raw] of Object.entries(query)) {
    if (raw === undefined || raw === null || raw === '') continue;
    if (Array.isArray(raw)) {
      if (raw.length === 0) continue;
      parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(raw.join(','))}`);
    } else {
      parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(String(raw))}`);
    }
  }
  return parts.length ? `?${parts.join('&')}` : '';
}

/** 后端 422 的 detail 是数组，其它情况是字符串 */
function extractDetail(body: unknown): string {
  if (!body || typeof body !== 'object') return '';
  const detail = (body as { detail?: unknown }).detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    return detail
      .map((item) => {
        if (item && typeof item === 'object') {
          const rec = item as { msg?: string; loc?: Array<string | number> };
          const loc = Array.isArray(rec.loc) ? rec.loc.filter((p) => p !== 'body').join('.') : '';
          return loc ? `${loc}: ${rec.msg ?? ''}` : (rec.msg ?? '');
        }
        return String(item);
      })
      .filter(Boolean)
      .join('；');
  }
  return '';
}

function messageForStatus(status: number, detail: string, path: string): string {
  if (detail) return detail;
  if (status === 400) return i18n.t('api:badRequest');
  if (status === 401) return i18n.t('api:unauthorized');
  if (status === 403) return i18n.t('api:forbidden');
  if (status === 404) return i18n.t('api:notFound', { path });
  if (status === 409) return i18n.t('api:conflict');
  if (status === 422) return i18n.t('api:unprocessable');
  if (status === 429) return i18n.t('api:tooManyRequests');
  if (status >= 500) return i18n.t('api:serverError', { status });
  return i18n.t('api:requestFailed', { status });
}

type UnauthorizedHandler = () => void;
const unauthorizedHandlers = new Set<UnauthorizedHandler>();
let lastUnauthorizedAt = 0;

/** AuthContext 注册：401 时清 token 并跳登录 */
export function onUnauthorized(handler: UnauthorizedHandler): () => void {
  unauthorizedHandlers.add(handler);
  return () => {
    unauthorizedHandlers.delete(handler);
  };
}

function emitUnauthorized(): void {
  const now = Date.now();
  unauthorizedHandlers.forEach((handler) => {
    try {
      handler();
    } catch {
      /* 单个处理函数异常不影响其它 */
    }
  });
  if (now - lastUnauthorizedAt > 3000) {
    lastUnauthorizedAt = now;
    notifyWarning(i18n.t('api:unauthorized'));
  }
}

const DEFAULT_TIMEOUT = 30_000;

function buildHeaders(body: unknown, accept = 'application/json'): Record<string, string> {
  const headers: Record<string, string> = { Accept: accept };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  // FormData（文件上传）必须让浏览器自己设 Content-Type（要带 boundary），
  // 手写 application/json 会让后端收不到文件
  const isFormData = typeof FormData !== 'undefined' && body instanceof FormData;
  if (body !== undefined && !isFormData) headers['Content-Type'] = 'application/json';
  return headers;
}

/** 带超时/外部 signal 的 fetch */
async function fetchWithTimeout(
  url: string,
  init: RequestInit,
  timeoutMs: number,
  signal?: AbortSignal,
): Promise<Response> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener('abort', () => controller.abort(), { once: true });
  }
  try {
    return await fetch(url, { ...init, signal: controller.signal, credentials: 'same-origin' });
  } finally {
    window.clearTimeout(timer);
  }
}

async function parseBody(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

export async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const {
    method = 'GET',
    query,
    body,
    silent,
    timeoutMs = DEFAULT_TIMEOUT,
    signal,
    authRedirect = true,
  } = options;

  const retries = options.retries ?? (method === 'GET' ? 1 : 0);
  const retryDelayMs = options.retryDelayMs ?? 400;
  const url = `${path}${buildQuery(query)}`;

  let response: Response | null = null;
  let lastNetworkError: ApiError | null = null;

  for (let attempt = 0; attempt <= retries; attempt += 1) {
    if (attempt > 0) await new Promise((resolve) => window.setTimeout(resolve, retryDelayMs * attempt));
    try {
      response = await fetchWithTimeout(
        url,
        {
          method,
          headers: buildHeaders(body),
          // FormData 原样交给 fetch（浏览器负责编码与 boundary），其它对象才 JSON 序列化
          body:
            body === undefined
              ? undefined
              : typeof FormData !== 'undefined' && body instanceof FormData
                ? (body as FormData)
                : JSON.stringify(body),
        },
        timeoutMs,
        signal,
      );
      lastNetworkError = null;
      break;
    } catch (err) {
      const aborted = (err as Error)?.name === 'AbortError';
      // 调用方主动取消（切换筛选/离开页面）：不提示、不重试
      if (aborted && signal?.aborted) throw new ApiError(0, i18n.t('api:cancelled'), path);
      lastNetworkError = new ApiError(0, aborted ? i18n.t('api:timeout') : i18n.t('api:networkError'), path);
      if (attempt === retries) {
        if (!silent) notifyError(lastNetworkError.message);
        throw lastNetworkError;
      }
    }
  }

  if (!response) {
    const error = lastNetworkError ?? new ApiError(0, i18n.t('api:networkError'), path);
    if (!silent) notifyError(error.message);
    throw error;
  }

  const payload = await parseBody(response);

  if (!response.ok) {
    const detail = extractDetail(payload);
    const message = messageForStatus(response.status, detail, path);
    const error = new ApiError(response.status, message, path, detail, payload);
    if (response.status === 401 && authRedirect) {
      setToken(null);
      emitUnauthorized();
    } else if (!silent) {
      notifyError(message);
    }
    throw error;
  }

  return payload as T;
}

export interface UploadProgress {
  loaded: number;
  total: number;
  /** 0-100；服务端没给长度时为 null */
  percent: number | null;
}

/**
 * 文件上传走 XHR：fetch 拿不到上传进度，跨境链路上传一个几 MB 的图片要几十秒，
 * 页面没有进度用户会以为没反应直接刷新，请求被浏览器中止（外网 nginx 记 499）。
 */
export function uploadWithProgress<T>(
  path: string,
  form: FormData,
  options: { timeoutMs?: number; onProgress?: (progress: UploadProgress) => void } = {},
): Promise<T> {
  const { timeoutMs = 300_000, onProgress } = options;
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', path, true);
    for (const [key, value] of Object.entries(buildHeaders(form))) xhr.setRequestHeader(key, value);
    xhr.timeout = timeoutMs;
    xhr.upload.onprogress = (event) => {
      if (!event.lengthComputable) {
        onProgress?.({ loaded: event.loaded, total: 0, percent: null });
        return;
      }
      onProgress?.({
        loaded: event.loaded,
        total: event.total,
        percent: Math.min(100, Math.round((event.loaded / event.total) * 100)),
      });
    };
    xhr.onload = () => {
      let payload: unknown = null;
      try {
        payload = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        payload = xhr.responseText;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(payload as T);
        return;
      }
      const detail = extractDetail(payload);
      const message = messageForStatus(xhr.status, detail, path);
      if (xhr.status === 401) {
        setToken(null);
        emitUnauthorized();
      } else {
        notifyError(message);
      }
      reject(new ApiError(xhr.status, message, path, detail, payload));
    };
    xhr.onerror = () => {
      const error = new ApiError(0, i18n.t('api:networkError'), path);
      notifyError(error.message);
      reject(error);
    };
    xhr.ontimeout = () => {
      const error = new ApiError(0, i18n.t('api:timeout'), path);
      notifyError(error.message);
      reject(error);
    };
    xhr.send(form);
  });
}

/**
 * 二进制下载（导出 CSV / ZIP）：
 * 后端回 text/csv 或 application/zip + Content-Disposition，这里把 Blob 与文件名一起交给页面，
 * 由页面决定是否直接触发下载（有的场景要先生成预览）。支持 GET 与 POST JSON body。
 */
export async function downloadFile(
  path: string,
  query?: Record<string, QueryValue>,
  options: RequestOptions = {},
): Promise<ExportResult> {
  const { method = 'GET', body, timeoutMs = 120_000, silent, signal, authRedirect = true } = options;
  const url = `${path}${buildQuery(query)}`;

  let response: Response;
  try {
    response = await fetchWithTimeout(
      url,
      {
        method,
        headers: buildHeaders(body, 'application/json, text/csv, application/zip, application/octet-stream, */*'),
        body:
          body === undefined
            ? undefined
            : typeof FormData !== 'undefined' && body instanceof FormData
              ? (body as FormData)
              : JSON.stringify(body),
      },
      timeoutMs,
      signal,
    );
  } catch (err) {
    if ((err as Error)?.name === 'AbortError' && signal?.aborted) {
      throw new ApiError(0, i18n.t('api:exportCancelled'), path);
    }
    const error = new ApiError(0, i18n.t('api:exportNetworkError'), path);
    if (!silent) notifyError(error.message);
    throw error;
  }

  if (!response.ok) {
    const payload = await parseBody(response);
    const detail = extractDetail(payload);
    const message = detail || i18n.t('api:exportFailed', { status: response.status });
    const error = new ApiError(response.status, message, path, detail, payload);
    if (response.status === 401 && authRedirect) {
      setToken(null);
      emitUnauthorized();
    } else if (!silent) {
      notifyError(message);
    }
    throw error;
  }

  const blob = await response.blob();
  const totalHeader = response.headers.get('X-Export-Total');
  return {
    blob,
    filename: filenameFromDisposition(response.headers.get('Content-Disposition'), 'export.csv'),
    total: totalHeader ? Number(totalHeader) : null,
    truncated: response.headers.get('X-Export-Truncated') === 'true',
  };
}

export const api = {
  get: <T>(path: string, query?: Record<string, QueryValue>, options?: RequestOptions) =>
    request<T>(path, { ...options, method: 'GET', query }),
  post: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>(path, { ...options, method: 'POST', body }),
  patch: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>(path, { ...options, method: 'PATCH', body }),
  put: <T>(path: string, body?: unknown, options?: RequestOptions) =>
    request<T>(path, { ...options, method: 'PUT', body }),
  del: <T>(path: string, query?: Record<string, QueryValue>, options?: RequestOptions) =>
    request<T>(path, { ...options, method: 'DELETE', query }),
  download: downloadFile,
};
