/**
 * 统一路径规范化工具（兼容 Windows 反斜杠与 POSIX 路径对比）。
 */

export function normPath(value: string): string {
  return (value || "").trim().replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
}

export function samePath(a: string, b: string): boolean {
  return normPath(a) === normPath(b);
}

export function pathBaseName(value: string): string {
  const cleaned = (value || "").trim().replace(/\\/g, "/").replace(/\/+$/, "");
  const idx = cleaned.lastIndexOf("/");
  return idx >= 0 ? cleaned.slice(idx + 1) || cleaned : cleaned;
}
