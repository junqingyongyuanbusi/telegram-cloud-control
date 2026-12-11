export interface OutputOptions {
  json?: boolean;
  table?: boolean;
  compact?: boolean;
  fields?: string;
}

function projectRow(row: unknown, fields: string[]): unknown {
  if (!row || typeof row !== "object" || Array.isArray(row)) return row;
  const obj = row as Record<string, unknown>;
  const picked: Record<string, unknown> = {};
  for (const field of fields) {
    if (field in obj) picked[field] = obj[field];
  }
  return picked;
}

export function applyFieldProjection(data: unknown, fieldsSpec?: string): unknown {
  if (!fieldsSpec?.trim()) return data;
  const fields = fieldsSpec
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  if (!fields.length) return data;

  if (Array.isArray(data)) {
    return data.map((row) => projectRow(row, fields));
  }
  if (data && typeof data === "object") {
    const record = data as Record<string, unknown>;
    if (Array.isArray(record.items)) {
      return { ...record, items: record.items.map((row) => projectRow(row, fields)) };
    }
    if (Array.isArray(record.endpoints)) {
      return { ...record, endpoints: record.endpoints.map((row) => projectRow(row, fields)) };
    }
    return projectRow(record, fields);
  }
  return data;
}

function formatCell(value: unknown, maxLen = 48): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "boolean") return value ? "true" : "false";
  const raw = typeof value === "object" ? JSON.stringify(value) : String(value);
  const single = raw.replace(/\s+/g, " ").trim();
  return single.length > maxLen ? `${single.slice(0, maxLen - 1)}…` : single;
}

function renderTable(rows: Record<string, unknown>[]): string {
  if (!rows.length) return "(empty)";
  const keys = Array.from(
    new Set(rows.flatMap((row) => Object.keys(row))),
  ).slice(0, 8);
  const widths = keys.map((k) =>
    Math.max(k.length, ...rows.map((r) => formatCell(r[k]).length)),
  );
  const line = (cells: string[]) => cells.map((c, i) => c.padEnd(widths[i])).join("  ");
  const header = line(keys);
  const sep = widths.map((w) => "-".repeat(w)).join("  ");
  const body = rows.map((r) => line(keys.map((k) => formatCell(r[k]))));
  return [header, sep, ...body].join("\n");
}

export function printResult(data: unknown, opts: OutputOptions = {}): void {
  const projected = applyFieldProjection(data, opts.fields);
  const useJson = opts.json || (!opts.table && !process.stdout.isTTY);

  if (useJson || !opts.table) {
    const space = opts.compact ? 0 : 2;
    process.stdout.write(`${JSON.stringify(projected, null, space)}\n`);
    return;
  }

  if (Array.isArray(projected) && projected.every((x) => x && typeof x === "object")) {
    process.stdout.write(`${renderTable(projected as Record<string, unknown>[])}\n`);
    return;
  }
  if (
    projected &&
    typeof projected === "object" &&
    Array.isArray((projected as Record<string, unknown>).items)
  ) {
    const obj = projected as Record<string, unknown>;
    const items = obj.items as Record<string, unknown>[];
    if ("total" in obj) {
      process.stdout.write(`total=${obj.total} (showing ${items.length})\n`);
    }
    process.stdout.write(`${renderTable(items)}\n`);
    return;
  }
  process.stdout.write(`${JSON.stringify(projected, null, 2)}\n`);
}
