import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export const DEFAULT_API_URL = "https://tgcc.nexory.top";

export interface ProfileEntry {
  url: string;
  key?: string;
  token?: string;
  username?: string;
}

export interface StoredConfig {
  activeProfile: string;
  profiles: Record<string, ProfileEntry>;
}

export interface ResolvedAuth {
  profile: string;
  url: string;
  token: string;
  source: "flag" | "env" | "config" | "none";
}

export function getConfigDir(): string {
  const custom = process.env.TGCC_CONFIG_DIR?.trim();
  if (custom) return custom;
  return path.join(os.homedir(), ".tgcc");
}

export function getConfigPath(): string {
  return path.join(getConfigDir(), "config.json");
}

export function normalizeBaseUrl(raw?: string): string {
  const cleaned = (raw || "").trim().replace(/\/+$/, "");
  if (!cleaned) return DEFAULT_API_URL;
  return cleaned.endsWith("/api") ? cleaned.slice(0, -4) : cleaned;
}

export function loadConfig(): StoredConfig {
  const filePath = getConfigPath();
  if (!fs.existsSync(filePath)) {
    return { activeProfile: "default", profiles: {} };
  }
  try {
    const parsed = JSON.parse(fs.readFileSync(filePath, "utf8")) as Partial<StoredConfig>;
    return {
      activeProfile: parsed.activeProfile || "default",
      profiles: parsed.profiles && typeof parsed.profiles === "object" ? parsed.profiles : {},
    };
  } catch {
    return { activeProfile: "default", profiles: {} };
  }
}

export function saveConfig(cfg: StoredConfig): string {
  const dir = getConfigDir();
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const filePath = getConfigPath();
  fs.writeFileSync(filePath, `${JSON.stringify(cfg, null, 2)}\n`, { mode: 0o600 });
  try {
    fs.chmodSync(filePath, 0o600);
  } catch {
    // 忽略不支持 chmod 的文件系统
  }
  return filePath;
}

export function resolveAuth(overrides: {
  url?: string;
  key?: string;
  profile?: string;
}): ResolvedAuth {
  const cfg = loadConfig();
  const profile =
    overrides.profile?.trim() ||
    process.env.TGCC_PROFILE?.trim() ||
    cfg.activeProfile ||
    "default";
  const entry = cfg.profiles[profile];

  const envUrl = process.env.TGCC_API_URL?.trim();
  const url = normalizeBaseUrl(overrides.url || envUrl || entry?.url || DEFAULT_API_URL);

  if (overrides.key?.trim()) {
    return { profile, url, token: overrides.key.trim(), source: "flag" };
  }
  const envKey = process.env.TGCC_API_KEY?.trim() || process.env.TGCC_TOKEN?.trim();
  if (envKey) {
    return { profile, url, token: envKey, source: "env" };
  }
  const stored = (entry?.key || entry?.token || "").trim();
  if (stored) {
    return { profile, url, token: stored, source: "config" };
  }
  return { profile, url, token: "", source: "none" };
}

export function maskSecret(value: string): string {
  if (!value) return "";
  if (value.length <= 10) return "****";
  return `${value.slice(0, 6)}...${value.slice(-5)}`;
}
