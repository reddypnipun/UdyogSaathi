import { ApiError } from "../api-error.ts";
import { HOSTED_API_URL } from "./config.ts";
import { clearUserRecovery } from "./recovery.ts";
import type { Session } from "./types";

type Listener = () => void;
const unsafe = new Set(["POST", "PUT", "PATCH", "DELETE"]);

/** Memory only: the cookie is HttpOnly and the CSRF token never enters browser storage. */
export class HostedClient {
  private base: string;
  private fetcher: typeof fetch;
  private sessionValue: Session | null = null;
  private switchingValue = false;
  private generation = 0;
  private controllers = new Set<AbortController>();
  private listeners = new Set<Listener>();
  constructor(base = HOSTED_API_URL, fetcher: typeof fetch = globalThis.fetch.bind(globalThis)) { this.base = base; this.fetcher = fetcher; }
  get session() { return this.sessionValue; }
  get epoch() { return this.generation; }
  get switching() { return this.switchingValue; }
  subscribe(listener: Listener) { this.listeners.add(listener); return () => { this.listeners.delete(listener); }; }
  private announce() { for (const listener of this.listeners) listener(); }
  private clearRequests() { this.generation++; for (const controller of this.controllers) controller.abort(); this.controllers.clear(); }
  private setSession(value: Session | null) {
    if (this.sessionValue?.selected_workspace_id !== value?.selected_workspace_id || this.sessionValue?.user.user_id !== value?.user.user_id || !value) this.clearRequests();
    if (this.sessionValue && this.sessionValue.user.user_id !== value?.user.user_id && typeof window !== "undefined") {
      try { clearUserRecovery(window.sessionStorage, this.sessionValue.user.user_id); } catch { /* storage may be disabled */ }
    }
    this.sessionValue = value;
    this.announce();
  }
  /** UI callbacks may compare this epoch before publishing a response. */
  isCurrent(epoch: number) { return epoch === this.generation; }
  async request<T>(method: string, path: string, body?: unknown, options: { workspace?: boolean; timeoutMs?: number } = {}): Promise<T> {
    const workspace = options.workspace ?? false;
    const selected = this.sessionValue?.selected_workspace_id;
    if (workspace && !selected) throw new ApiError(409, "Select a workspace first.");
    const epoch = this.generation;
    const controller = new AbortController();
    this.controllers.add(controller);
    const timer = options.timeoutMs ? setTimeout(() => controller.abort(), options.timeoutMs) : null;
    const headers: Record<string, string> = {};
    const upload = typeof Blob !== "undefined" && body instanceof Blob;
    if (upload) headers["Content-Type"] = (body as Blob).type;
    else if (body !== undefined) headers["Content-Type"] = "application/json";
    if (unsafe.has(method) && this.sessionValue?.csrf_token) headers["X-CSRF-Token"] = this.sessionValue.csrf_token;
    if (workspace && selected) headers["X-Udyog-Workspace"] = selected;
    try {
      const response = await this.fetcher(`${this.base}${path}`, { method, headers, credentials: "include", cache: "no-store", body: upload ? body as Blob : body === undefined ? undefined : JSON.stringify(body), signal: controller.signal });
      if (!response.ok) {
        let detail = response.statusText || `HTTP ${response.status}`;
        try { const data = await response.json(); detail = typeof data.detail === "string" ? data.detail : detail; } catch { /* preserve status */ }
        const retry = Number(response.headers.get("retry-after"));
        const retryAfter = Number.isFinite(retry) && retry > 0 ? Math.ceil(retry) : null;
        if (epoch === this.generation && response.status === 401 && path !== "/auth/login") this.setSession(null);
        if (epoch === this.generation && response.status === 409 && workspace && detail === "The selected workspace has changed. Reload and choose a workspace.") void this.restore().catch(() => {});
        throw new ApiError(response.status, detail, retryAfter);
      }
      const data = await response.json() as T;
      if (workspace && epoch !== this.generation) throw new ApiError(409, "Workspace changed. Reload this view.");
      return data;
    } catch (error) {
      if (error instanceof ApiError) throw error;
      if (controller.signal.aborted) throw new ApiError(-1, "Request interrupted or timed out. Check its stored status before retrying.");
      throw new ApiError(0, "Network unavailable. Check connection and retry safely.");
    } finally { if (timer) clearTimeout(timer); this.controllers.delete(controller); }
  }
  async restore() {
    const epoch = this.generation;
    try { const value = await this.request<Session>("GET", "/auth/session"); if (this.isCurrent(epoch) && !this.switchingValue) this.setSession(value); return value; }
    catch (error) { if (error instanceof ApiError && error.status === 401) return null; throw error; }
  }
  async login(username: string, password: string) { this.clearRequests(); const epoch = this.generation; const value = await this.request<Session>("POST", "/auth/login", { username, password }); if (!this.isCurrent(epoch)) throw new ApiError(409, "Session changed while signing in."); this.setSession(value); return value; }
  async logout() { this.clearRequests(); const epoch = this.generation; try { await this.request("POST", "/auth/logout", {}); } finally { if (this.isCurrent(epoch)) this.setSession(null); } }
  async select(workspace_id: string) {
    this.clearRequests(); // old workspace results are invalid even while the switch is in flight
    const epoch = this.generation;
    this.switchingValue = true;
    this.announce();
    try { const value = await this.request<Session>("POST", "/auth/workspace", { workspace_id }); if (!this.isCurrent(epoch)) throw new ApiError(409, "Session changed while switching workspace."); this.switchingValue = false; this.setSession(value); return value; }
    catch (error) { if (this.isCurrent(epoch)) { this.switchingValue = false; await this.restore().catch(() => {}); } throw error; }
  }
}
export const hostedClient = new HostedClient();
