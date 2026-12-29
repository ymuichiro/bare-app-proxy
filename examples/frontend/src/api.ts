export interface Identity {
  principalId: string;
  displayName: string | null;
  csrfToken: string;
  sessionExpiresAt: string;
  refreshAvailable: boolean;
}
export interface FileItem { id: string; filename: string; size: number | null; status: string; }
export class ApiError extends Error {
  constructor(readonly status: number, readonly code: string, readonly requestId: string | null) {
    super(`${status} · ${code}${requestId ? ` (${requestId})` : ""}`);
  }
}
function record(value: unknown): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)) throw new Error("Invalid JSON object");
  return value as Record<string, unknown>;
}
function string(value: unknown): string {
  if (typeof value !== "string") throw new Error("Invalid JSON string");
  return value;
}
function fileId(value: unknown): string {
  const id = string(value);
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(id)) throw new Error("Invalid file ID");
  return id;
}
function number(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value)) throw new Error("Invalid JSON number");
  return value;
}
// Runtime validation occurs at the network boundary, not in every component.
function identity(value: unknown): Identity {
  const v = record(value);
  if (v.authenticated !== true || typeof v.refreshAvailable !== "boolean") throw new Error("Invalid session response");
  const sessionExpiresAt = string(v.sessionExpiresAt);
  if (!Number.isFinite(Date.parse(sessionExpiresAt))) throw new Error("Invalid session expiry");
  return { principalId: string(v.principalId), displayName: v.displayName === null ? null : string(v.displayName),
    csrfToken: string(v.csrfToken), sessionExpiresAt, refreshAvailable: v.refreshAvailable };
}
let current: Identity | null = null;
let refreshing: Promise<Identity> | null = null;

export async function request(path: string, init: RequestInit = {}): Promise<Response> {
  // Only known same-origin endpoints receive the CSRF token.
  if (!/^\/(api|auth|storage)\//.test(path)) throw new Error("Unexpected API path");
  const headers = new Headers(init.headers);
  if (!["GET", "HEAD", "OPTIONS"].includes((init.method ?? "GET").toUpperCase())) {
    if (!current) throw new ApiError(401, "authentication_required", null);
    headers.set("X-CSRF-Token", current.csrfToken);
  }
  const response = await fetch(path, { ...init, headers, credentials: "same-origin", cache: "no-store" });
  if (!response.ok) {
    const body: unknown = await response.json().catch(() => null);
    let code = response.statusText || "request_failed";
    if (body && typeof body === "object" && "error" in body) {
      const error = (body as Record<string, unknown>).error;
      if (error && typeof error === "object" && "code" in error && typeof error.code === "string") code = error.code;
    }
    throw new ApiError(response.status, code, response.headers.get("x-request-id"));
  }
  return response;
}
export async function session(): Promise<Identity> {
  current = identity(await (await request("/auth/me")).json());
  return current;
}
export async function refresh(): Promise<Identity> {
  if (!refreshing) {
    refreshing = (async () => {
      try { await request("/auth/refresh", { method: "POST" }); }
      catch (e) {
        // A parallel tab may have renewed the shared cookie. Do not replay business requests.
        if (!(e instanceof ApiError && e.status === 409)) throw e;
        await new Promise((resolve) => setTimeout(resolve, 1100));
      }
      return session();
    })().finally(() => { refreshing = null; });
  }
  return refreshing;
}
export async function logout(): Promise<void> {
  await request("/auth/logout", { method: "POST" });
  current = null;
}
export async function listFiles(): Promise<FileItem[]> {
  const v = record(await (await request("/api/files")).json());
  if (!Array.isArray(v.files)) throw new Error("Invalid file list");
  return v.files.map((raw) => { const f = record(raw); return {
    id: fileId(f.id), filename: string(f.filename), status: string(f.status), size: f.size === null ? null : number(f.size),
  }; });
}
export async function upload(file: File): Promise<string> {
  const initialized = record(await (await request("/api/files/init", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename: file.name, sizeBytes: file.size }),
  })).json());
  const id = fileId(initialized.fileId);
  // Browser sets Content-Length for a File. JavaScript must not set that forbidden header.
  await request(`/storage/files/${id}`, { method: "PUT", body: file, headers: { "Content-Type": "application/octet-stream" } });
  return id;
}
