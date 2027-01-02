/**
 * @file api.ts
 * @description 前端 HTTP API 通信与拦截器中枢
 *
 * 核心架构特性：
 * 1. 基于 Axios 统一封装网络客户端实例 `apiClient`，开启 `withCredentials` 携带同源 HttpOnly Session Cookie；
 * 2. 响应拦截器：捕获 401 清理认证缓存并切换回登录态，解包 FastAPI 的字符串/数组 `detail` 错误提示；
 * 3. SSE：同源 `EventSource("/api/progress/stream")` 自动附带 Cookie 完成鉴权并接收实时进度。
 */

import axios, { type AxiosError } from "axios";
import { ref } from "vue";
import { t } from "./i18n";
import type {
  BoardTask,
  BoardSnapshot,
  BotDutyStatus,
  FolderRouteItem,
  FsNode,
  ManualDispatchPayload,
  ManualDispatchResult,
  ObserverPathInfo,
  ObserverRootItem,
  SessionLoginResult,
  SessionMeta,
  SessionMode,
  SystemVersionInfo,
  UnmatchedFile,
  UploadConfig,
  UploadProgress,
  WorkerSnapshot,
} from "./types";

// ── Token 本地存储与持久化 ──────────────────────────────────────

/** 未登录或仍须修改初始密码时为 true，看板和轮询先停住。 */
export const authRequired = ref(true);

export type AuthStatus = {
  owner_exists: boolean;
  authenticated: boolean;
  username: string | null;
  must_change_password: boolean;
};

let _authStatusCache: { data: AuthStatus; time: number } | null = null;

export function clearAuthStatusCache(): void {
  _authStatusCache = null;
}

export async function fetchAuthStatus(force = false): Promise<AuthStatus> {
  const now = Date.now();
  if (!force && _authStatusCache && now - _authStatusCache.time < 5000) {
    return _authStatusCache.data;
  }
  const res = await apiClient.get<AuthStatus>("/api/auth/status");
  _authStatusCache = { data: res.data, time: now };
  return res.data;
}

export async function loginAdmin(payload: { username: string; password: string }): Promise<AuthStatus> {
  clearAuthStatusCache();
  const res = await apiClient.post<AuthStatus & { ok: boolean }>("/api/auth/login", payload);
  return res.data;
}

export async function logoutAdmin(): Promise<void> {
  clearAuthStatusCache();
  clearSettingsCache();
  await apiClient.post("/api/auth/logout");
}

export async function changeAdminUsername(payload: {
  current_password: string;
  username: string;
}): Promise<string> {
  clearAuthStatusCache();
  const res = await apiClient.post<{ username: string }>("/api/auth/username", payload);
  return res.data.username;
}

export async function changeAdminPassword(payload: {
  current_password: string;
  new_password: string;
  new_password_again: string;
  username?: string;
}): Promise<void> {
  clearAuthStatusCache();
  await apiClient.post("/api/auth/password", payload);
}

// ── Axios 客户端实例与全局拦截器 ─────────────────────────────────

export const apiClient = axios.create({
  timeout: 15000,
  withCredentials: true,
  headers: {
    "Content-Type": "application/json",
  },
});

const PUBLIC_AUTH_PATHS = ["/api/auth/status", "/api/system/version", "/api/health"];

/**
 * 【响应拦截器】
 * 集中接管服务端异常响应：
 * 1. 遇到 401 时清掉状态缓存并标记 authRequired，页面改回登录卡；
 * 2. 公开探活/状态接口的 200 不清 authRequired，避免误启动后台轮询；
 * 3. 自动抽取后端 FastAPI 异常模型中的 `detail` 字段（含 422 校验数组）。
 */
apiClient.interceptors.response.use(
  (response) => {
    const url = String(response.config?.url || "");
    const isPublic = PUBLIC_AUTH_PATHS.some((path) => url === path || url.startsWith(`${path}?`));
    if (!isPublic && authRequired.value) {
      authRequired.value = false;
    }
    return response;
  },
  (error: AxiosError<{ detail?: unknown }>) => {
    // 捕获鉴权异常 (401)
    if (error.response?.status === 401) {
      clearAuthStatusCache();
      authRequired.value = true;
    }

    // 统一提取服务端明确给出的 detail 错误提示（含 FastAPI 422 数组）
    let message = error.message || t("api.network");
    const detail = error.response?.data?.detail;
    if (typeof detail === "string" && detail) {
      message = detail;
    } else if (Array.isArray(detail)) {
      const joined = detail
        .map((item) =>
          typeof item === "string"
            ? item
            : item && typeof item === "object" && "msg" in item
              ? String((item as { msg?: unknown }).msg ?? "")
              : JSON.stringify(item),
        )
        .filter(Boolean)
        .join("; ");
      if (joined) {
        message = joined;
      }
    }

    error.message = message;
    return Promise.reject(error);
  },
);

// ── Worker 节点控制相关 API ────────────────────────────────────

/**
 * 拉取当前所有已挂载的 Worker 状态快照列表
 */
export function normalizeDuty(raw: Partial<BotDutyStatus> | null | undefined): BotDutyStatus {
  const activeCount = Number(raw?.active_count);
  const shift = Number(raw?.shift_seconds);
  const rest = Number(raw?.rest_seconds);
  const enabled = raw?.enabled === true;
  return {
    enabled,
    active_count: Number.isFinite(activeCount) && activeCount >= 1 ? Math.min(64, Math.floor(activeCount)) : 3,
    shift_seconds: Number.isFinite(shift) && shift >= 0 ? Math.min(86400, Math.floor(shift)) : 480,
    rest_seconds: Number.isFinite(rest) && rest >= 0 ? Math.min(86400, Math.floor(rest)) : 480,
    phase: typeof raw?.phase === "string" && raw.phase ? raw.phase : enabled ? "waiting" : "off",
    shift_remaining_seconds: Math.max(0, Math.floor(Number(raw?.shift_remaining_seconds) || 0)),
    active: Array.isArray(raw?.active) ? raw.active.map((name) => String(name)) : [],
    next_rest_seconds: Math.max(0, Math.floor(Number(raw?.next_rest_seconds) || 0)),
    clock_started: raw?.clock_started === true,
  };
}

export async function fetchWorkers(): Promise<WorkerSnapshot[]> {
  const res = await apiClient.get<{ items: WorkerSnapshot[] }>("/api/workers");
  return res.data.items;
}

/** 席位列表和轮换状态一次取回。旧接口没有 duty 时按关闭处理。 */
export async function fetchWorkerPanel(): Promise<{ items: WorkerSnapshot[]; duty: BotDutyStatus }> {
  const res = await apiClient.get<{ items?: WorkerSnapshot[]; duty?: Partial<BotDutyStatus> }>("/api/workers");
  return {
    items: res.data.items ?? [],
    duty: normalizeDuty(res.data.duty),
  };
}

export async function saveBotDuty(payload: {
  enabled: boolean;
  active_count: number;
  shift_seconds: number;
  rest_seconds: number;
}): Promise<BotDutyStatus> {
  const res = await apiClient.put<Partial<BotDutyStatus>>("/api/workers/duty", payload);
  return normalizeDuty({ ...payload, ...res.data, enabled: res.data.enabled ?? payload.enabled });
}

/**
 * 临时禁用指定名称的 Worker（停止接收新分配的任务）
 * @param name Worker 实例标识名
 */
export async function disableWorker(name: string): Promise<void> {
  await apiClient.post(`/api/workers/${encodeURIComponent(name)}/disable`);
}

/**
 * 重新启用指定名称的 Worker（恢复抢单与队列分配）
 * @param name Worker 实例标识名
 */
export async function enableWorker(name: string): Promise<void> {
  await apiClient.post(`/api/workers/${encodeURIComponent(name)}/enable`);
}

/**
 * 物理删除指定名称的 Worker（删除对应 .session 文件并将未完成任务重置回待发队列）
 * @param name Worker 实例标识名
 */
export async function deleteWorker(name: string): Promise<void> {
  await apiClient.delete(`/api/workers/${encodeURIComponent(name)}`);
}

export async function openUserAccount(name: string): Promise<void> {
  await apiClient.post(`/api/accounts/${encodeURIComponent(name)}/open`);
}

export async function closeUserAccount(name: string): Promise<void> {
  await apiClient.post(`/api/accounts/${encodeURIComponent(name)}/close`);
}

export async function joinUserUpload(name: string): Promise<void> {
  await apiClient.post(`/api/accounts/${encodeURIComponent(name)}/upload`);
}

export async function leaveUserUpload(name: string): Promise<void> {
  await apiClient.delete(`/api/accounts/${encodeURIComponent(name)}/upload`);
}

// ── 上传配置 (upload.toml) 相关 API ────────────────────────────

function settleDelaySeconds(value: unknown): number {
  const parsed = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(parsed) || parsed <= 0) return 0;
  return Math.min(86400, Math.floor(parsed));
}

/**
 * 内部辅助函数：规范化配置中的监听目录结构，提取路径字符串数组
 */
export function normalizeSettings(data: UploadConfig): UploadConfig {
  const infos: ObserverPathInfo[] = data.observer_path_infos ?? [];
  const paths = infos.length ? infos.map((item) => item.path) : data.observer_paths;
  return {
    ...data,
    watch_enabled: data.watch_enabled !== false,
    observer_roots: data.observer_roots ?? [],
    observer_paths: paths,
    observer_path_infos: infos,
    caption_template: data.caption_template ?? "",
    routes: (data.routes ?? []).map((item) => ({
      ...item,
      enabled: item.enabled !== false,
      platform: item.platform || "telegram",
      dest_id: item.dest_id || (item.chat_id ? String(item.chat_id) : ""),
      caption_template: item.caption_template ?? null,
      preview: item.preview ?? null,
      grid_layout: item.grid_layout ?? null,
      topic_mode: item.topic_mode ?? null,
      topic_id: item.topic_id ?? null,
      settle_delay_seconds: settleDelaySeconds(item.settle_delay_seconds),
    })),
    chats: (data.chats ?? []).map((item) => ({
      chat_id: item.chat_id,
      alias: item.alias ?? "",
      title: item.title ?? "",
    })),
    drive_folders: data.drive_folders ?? [],
    auto_slice: data.auto_slice === true,
    grid_layout: data.grid_layout || "3x5",
    grid_timestamp: data.grid_timestamp !== false,
    grid_metadata: data.grid_metadata !== false,
    revision: data.revision,
    schedule_order:
      data.schedule_order === "natural" ||
      data.schedule_order === "created" ||
      data.schedule_order === "smallest"
        ? data.schedule_order
        : "oldest",
  };
}

export interface DialogChat {
  id: number;
  title: string;
  type: "group" | "channel";
  forum?: boolean;
}

export interface ForumTopic {
  topic_id: number;
  title: string;
}

export async function fetchChatTopics(
  chatId: number,
  refresh = false,
): Promise<{ forum: boolean; topics: ForumTopic[]; reason: string }> {
  const res = await apiClient.get<{
    forum: boolean;
    topics: ForumTopic[];
    reason?: string;
  }>(`/api/chats/${chatId}/topics`, { params: { refresh: refresh ? 1 : 0 } });
  return { forum: res.data.forum, topics: res.data.topics ?? [], reason: res.data.reason || "" };
}

export async function createChatTopic(chatId: number, title: string): Promise<ForumTopic> {
  const res = await apiClient.post<ForumTopic>(`/api/chats/${chatId}/topics`, { title });
  return res.data;
}

export async function renameChatTopic(chatId: number, topicId: number, title: string): Promise<void> {
  await apiClient.patch(`/api/chats/${chatId}/topics/${topicId}`, { title });
}

export async function deleteChatTopic(chatId: number, topicId: number): Promise<void> {
  await apiClient.delete(`/api/chats/${chatId}/topics/${topicId}`);
}

export async function fetchDialogChats(): Promise<{
  items: DialogChat[];
  online: boolean;
  reason: string;
}> {
  // 读取后端通过个人账号可见的群组/频道，供配置面板选择目标。
  const res = await apiClient.get<{ items: DialogChat[]; online: boolean; reason?: string }>("/api/chats");
  return { items: res.data.items, online: res.data.online, reason: res.data.reason || "" };
}

/** 强制后端从 Telegram 全量校准群组/频道缓存。 */
export async function syncDialogChats(): Promise<{
  items: DialogChat[];
  online: boolean;
  reason: string;
}> {
  const res = await apiClient.post<{ items: DialogChat[]; online: boolean; reason?: string }>("/api/chats/sync");
  return { items: res.data.items, online: res.data.online, reason: res.data.reason || "" };
}

export async function fetchUnmatched(): Promise<UnmatchedFile[]> {
  // 获取没有命中目录路由、因此未进入上传队列的文件。
  const res = await apiClient.get<{ items: UnmatchedFile[]; count: number }>("/api/unmatched");
  return res.data.items;
}

export async function resolveChat(chatId: number): Promise<{ id: number; title: string }> {
  // 让后端通过 Telegram 查询指定 chat_id 的官方标题。
  const res = await apiClient.post<{ id: number; title: string }>("/api/chats/resolve", {
    chat_id: chatId,
  });
  return res.data;
}

/**
 * 读取当前系统正在运行的生效配置参数
 */
let _settingsCache: { data: UploadConfig; time: number } | null = null;

export function clearSettingsCache(): void {
  _settingsCache = null;
}

export async function fetchSettings(force = false): Promise<UploadConfig> {
  const now = Date.now();
  if (!force && _settingsCache && now - _settingsCache.time < 10000) {
    return JSON.parse(JSON.stringify(_settingsCache.data));
  }
  const res = await apiClient.get<UploadConfig>("/api/settings");
  const normalized = normalizeSettings(res.data);
  _settingsCache = { data: normalized, time: now };
  return normalized;
}

/**
 * 将新的配置参数持久化写入 upload.toml，并在后端内存中实现热生效
 * @param payload 用户提交的表单配置
 */
export async function saveSettings(payload: UploadConfig): Promise<UploadConfig> {
  const res = await apiClient.put<UploadConfig>("/api/settings", {
    ...payload,
    observer_paths: payload.observer_paths,
  });
  const normalized = normalizeSettings(res.data);
  _settingsCache = { data: normalized, time: Date.now() };
  return normalized;
}

/**
 * 【L1 快捷接口】一键切换全局自动监控总开关
 */
export async function toggleGlobalWatch(): Promise<{ watch_enabled: boolean; observer_roots?: ObserverRootItem[]; revision?: number }> {
  const res = await apiClient.post<{ watch_enabled: boolean; observer_roots?: ObserverRootItem[]; revision?: number }>("/api/settings/watch/toggle");
  clearSettingsCache();
  return res.data;
}

/**
 * 【L2 快捷接口】单个物理根路径独立启停开关
 */
export async function toggleRootPath(path: string): Promise<{ path: string; observer_roots: ObserverRootItem[]; watch_enabled?: boolean; revision?: number }> {
  const res = await apiClient.post<{ path: string; observer_roots: ObserverRootItem[]; watch_enabled?: boolean; revision?: number }>("/api/settings/roots/toggle", {
    path,
  });
  clearSettingsCache();
  return res.data;
}

/**
 * 【L3 快捷接口】单个子目录路由独立启停开关
 */
export async function toggleRoutePath(path: string): Promise<{ path: string; routes: FolderRouteItem[]; revision?: number }> {
  const res = await apiClient.post<{ path: string; routes: FolderRouteItem[]; revision?: number }>("/api/settings/routes/toggle", {
    path,
  });
  clearSettingsCache();
  return res.data;
}

/**
 * 递归/按需获取映射目录下的直接子文件夹与文件（支持任务状态与路由归属）
 */
export async function fetchFsNodes(path?: string): Promise<FsNode[]> {
  const res = await apiClient.get<{ items: FsNode[]; path: string }>("/api/fs/nodes", {
    params: path ? { path } : {},
  });
  return res.data.items;
}

export interface IdentityInfo {
  api_id: number;
  api_hash_masked: string;
  configured: boolean;
  source?: string;
}

export async function fetchIdentity(): Promise<IdentityInfo> {
  // 获取 API_ID 和掩码后的 API_HASH，不返回完整凭据。
  const res = await apiClient.get<IdentityInfo>("/api/identity");
  return res.data;
}

export async function saveIdentity(payload: { api_id: number; api_hash: string }): Promise<void> {
  // 写入 data/telegram.json，并由当前进程热注入，不需要重启。
  await apiClient.put("/api/identity", payload);
}

export async function restartProcess(): Promise<void> {
  // 请求后端停止当前流水线并拉起新进程，使身份配置生效。
  await apiClient.post("/api/process/restart");
}

// ── Session 授权登录流程 API ───────────────────────────────────

/**
 * 获取本地已有 Session 文件列表与默认群组配置
 */
export async function fetchSessionMeta(): Promise<SessionMeta> {
  const res = await apiClient.get<SessionMeta>("/api/sessions");
  return res.data;
}

/** true 有个人号，false 确认没有，null 是列表没读到，不能当成没登录。 */
export async function hasTelegramUser(): Promise<boolean | null> {
  try {
    const meta = await fetchSessionMeta();
    return (meta.accounts ?? []).some((item) => item.kind === "user");
  } catch {
    return null;
  }
}

/**
 * 第一步：发起新的 Session 登录握手（Bot Token 校验或向手机号下发验证码）
 */
export async function pollSessionLogin(loginId: string): Promise<SessionLoginResult> {
  // 二维码登录期间只读状态；二维码是否刷新、是否扫码成功由后端决定。
  const res = await apiClient.get<SessionLoginResult>(`/api/sessions/login/${loginId}`);
  return res.data;
}

/** 取消未完成的登录，通知后端立即释放客户端和临时 session。 */
export async function cancelSessionLogin(loginId: string): Promise<void> {
  await apiClient.delete(`/api/sessions/login/${loginId}`);
}

export async function startSessionLogin(payload: {
  mode: SessionMode;
  bot_token: string;
  phone: string;
  bind_group: boolean;
  group_id: number | null;
  force: boolean;
}): Promise<SessionLoginResult> {
  // 统一入口：后端按 mode 分流到 Bot、手机号或按需建立 QR 连接。
  const res = await apiClient.post<SessionLoginResult>("/api/sessions/start", payload);
  return res.data;
}

/**
 * 第二步：提交手机号收到的短信或 Telegram 官方服务通知验证码
 */
export async function submitSessionCode(login_id: string, code: string): Promise<SessionLoginResult> {
  // 继续使用后端保存的手机号客户端，不能在浏览器侧重新创建登录会话。
  const res = await apiClient.post<SessionLoginResult>("/api/sessions/code", { login_id, code });
  return res.data;
}

/**
 * 第三步（可选）：若账号开启了两步验证，向服务端提交 2FA 云端密码
 */
export async function submitSessionPassword(
  login_id: string,
  password: string,
): Promise<SessionLoginResult> {
  // 继续使用同一个 pending 客户端提交 2FA，成功后由后端落盘 session。
  const res = await apiClient.post<SessionLoginResult>("/api/sessions/password", {
    login_id,
    password,
  });
  return res.data;
}

// ── 任务看板 ───────────────────────────────────────────────────

/**
 * 拉取看板任务快照（进行中全量 + 最近失败），上传中叠实时进度
 */
export async function deleteRoute(path: string): Promise<void> {
  await apiClient.patch("/api/settings/routes", { path, action: "delete" });
  clearSettingsCache();
}

export interface ClusterNodeInfo {
  node_id: string;
  display_name: string;
  last_seen_at: string;
}

export async function fetchClusterNodes(): Promise<{
  current_node_id: string;
  nodes: ClusterNodeInfo[];
}> {
  const res = await apiClient.get<{ current_node_id: string; nodes: ClusterNodeInfo[] }>("/api/nodes");
  return res.data;
}

export async function fetchStatusPage(
  status: "failed" | "oversized",
  page: number,
  pageSize = 50,
  nodeId?: string | null,
): Promise<{ items: BoardTask[]; total: number; page: number; page_size: number }> {
  const params: Record<string, unknown> = { page, page_size: pageSize };
  if (nodeId) params.node_id = nodeId;
  const res = await apiClient.get(`/api/tasks/${status}`, { params });
  return res.data;
}

export async function fetchBoardTasks(nodeId?: string | null): Promise<BoardSnapshot> {
  const params: Record<string, unknown> = {};
  if (nodeId) params.node_id = nodeId;
  const res = await apiClient.get<BoardSnapshot>("/api/tasks", { params });
  return res.data;
}

export async function cancelQueuedTask(taskId: number): Promise<void> {
  await apiClient.post(`/api/tasks/${taskId}/cancel`);
}

export async function retryBoardTask(taskId: number): Promise<string> {
  const res = await apiClient.post<{ status: string }>(`/api/tasks/${taskId}/retry`);
  return res.data.status;
}

export async function dispatchOversizedTask(taskId: number): Promise<void> {
  await apiClient.post(`/api/tasks/${taskId}/dispatch-user`);
}

export async function sliceOversizedTask(taskId: number, parts: number): Promise<void> {
  await apiClient.post(`/api/tasks/${taskId}/slice`, { parts });
}

export async function continueSliceTask(taskId: number): Promise<void> {
  await apiClient.post(`/api/tasks/${taskId}/slice-continue`);
}

export async function retryAllFailedTasks(): Promise<{
  retried: number;
  skipped: number;
  parked: number;
}> {
  const res = await apiClient.post<{
    ok: boolean;
    retried: number;
    skipped: number;
    parked?: number;
  }>("/api/tasks/retry-failed");
  return { retried: res.data.retried, skipped: res.data.skipped, parked: res.data.parked ?? 0 };
}

export async function deleteFailedTask(taskId: number): Promise<void> {
  await apiClient.delete(`/api/tasks/${taskId}`);
}

export async function deleteSelectedFailedTasks(ids: number[]): Promise<number> {
  const res = await apiClient.post<{ ok: boolean; deleted: number }>("/api/tasks/failed/delete", {
    ids,
  });
  return res.data.deleted;
}

export async function deleteAllFailedTasks(): Promise<number> {
  const res = await apiClient.delete<{ ok: boolean; deleted: number }>("/api/tasks/failed");
  return res.data.deleted;
}

export interface SkippedTask {
  id: number;
  file_name: string;
  reason: string;
}

export interface SuccessRecord {
  id: number;
  file_name: string;
  file_size: number;
  folder_name: string | null;
  finished_at: string | null;
  part_label: string | null;
  part_index?: number | null;
  part_count?: number | null;
  dest_name?: string | null;
  message_url?: string | null;
}

export interface SuccessPage {
  items: SuccessRecord[];
  total: number;
  page: number;
  page_size: number;
}

export async function sliceOversizedBatch(
  ids: number[],
): Promise<{ queued: number; skipped: SkippedTask[] }> {
  const res = await apiClient.post<{ queued: number; skipped: SkippedTask[] }>(
    "/api/tasks/oversized/slice",
    { ids },
  );
  return { queued: res.data.queued, skipped: res.data.skipped ?? [] };
}

export async function dispatchOversizedBatch(
  ids: number[],
): Promise<{ assigned: number; skipped: SkippedTask[] }> {
  const res = await apiClient.post<{ assigned: number; skipped: SkippedTask[] }>(
    "/api/tasks/oversized/dispatch-user",
    { ids },
  );
  return { assigned: res.data.assigned, skipped: res.data.skipped ?? [] };
}

export async function deleteSelectedOversizedTasks(
  ids: number[],
): Promise<{ deleted: number; skipped: SkippedTask[] }> {
  const res = await apiClient.post<{ deleted: number; skipped: SkippedTask[] }>(
    "/api/tasks/oversized/delete",
    { ids },
  );
  return { deleted: res.data.deleted, skipped: res.data.skipped ?? [] };
}

export async function deleteAllOversizedTasks(): Promise<{
  deleted: number;
  skipped: SkippedTask[];
}> {
  const res = await apiClient.delete<{ deleted: number; skipped: SkippedTask[] }>(
    "/api/tasks/oversized",
  );
  return { deleted: res.data.deleted, skipped: res.data.skipped ?? [] };
}

export async function fetchSuccessPage(
  scope: "today" | "all",
  page: number,
  pageSize = 50,
  nodeId?: string | null,
  q?: string,
): Promise<SuccessPage> {
  const params: Record<string, unknown> = { scope, page, page_size: pageSize };
  if (nodeId) params.node_id = nodeId;
  if (q && q.trim()) params.q = q.trim();
  const res = await apiClient.get<SuccessPage>("/api/tasks/success", { params });
  return res.data;
}

// ── SSE 实时进度长连接 ─────────────────────────────────────────

/**
 * 建立 Server-Sent Events (SSE) 进度推送长连接
 * @param onEvent 接收到单个任务进度更新时的回调函数
 * @param onError 网络闪断或长连接异常时的回调处理
 * @returns 原生 EventSource 实例（调用方负责在组件卸载时 close）
 */
export async function openProgressStream(
  onEvent: (progress: UploadProgress) => void,
  onError?: () => void,
): Promise<EventSource> {
  const source = new EventSource("/api/progress/stream");

  source.addEventListener("progress", (event: Event) => {
    const message = event as MessageEvent<string>;
    try {
      const progress = JSON.parse(message.data) as UploadProgress;
      onEvent(progress);
    } catch {
      // 忽略异常格式的进度帧，避免未捕获异常打断事件监听
    }
  });

  source.onerror = () => {
    onError?.();
  };

  return source;
}

let _versionCache: SystemVersionInfo | null = null;

export async function fetchSystemVersion(): Promise<SystemVersionInfo> {
  if (_versionCache) return _versionCache;
  const res = await apiClient.get<SystemVersionInfo>("/api/system/version");
  _versionCache = res.data;
  return res.data;
}

/**
 * 手动投递文件入库上传任务 (POST /api/tasks/dispatch)
 */
export async function dispatchManualTasks(payload: ManualDispatchPayload): Promise<ManualDispatchResult> {
  const res = await apiClient.post<ManualDispatchResult>("/api/tasks/dispatch", payload);
  return res.data;
}


