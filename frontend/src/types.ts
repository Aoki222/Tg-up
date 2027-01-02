/**
 * @file types.ts
 * @description 前端核心 TypeScript 类型与接口定义
 * 包含上传进度数据模型、Worker 节点状态快照、热更配置项以及 Session 登录流程协议。
 */

// ── 上传进度相关类型 ───────────────────────────────────────────

/** 上传任务生命周期阶段：正在上传 | 上传成功 | 失败 | 触发限流等待 */
export type ProgressStage = "uploading" | "success" | "failed" | "flood_wait";

/** 后端 SSE 流式下发及快照中的原始上传进度事件对象 */
export interface UploadProgress {
  /** 任务唯一标识 ID */
  task_id: number;
  /** 执行该上传任务的 Worker 实例名（对应 sessions/<name>.session） */
  worker_name: string;
  /** 视频/文件原始文件名 */
  file_name: string;
  /** 当前已传输字节数（若是相册聚合任务，则为已传文件个数） */
  current: number;
  /** 文件总字节数（若是相册聚合任务，则为总文件个数） */
  total: number;
  /** 上传百分比（0.0 ~ 100.0） */
  percent: number;
  /** 当前上传阶段状态 */
  stage: ProgressStage;
  /** 附加消息（如异常错误原因、限流倒计时等） */
  message: string;
  /** 服务端 EMA 速度（字节/秒）。相册或未知为 0 */
  speed_bps: number;
  /** 剩余秒数。未知为 -1 */
  eta_seconds: number;
  part_index?: number | null;
  part_count?: number | null;
}

/** 后端任务生命周期。看板：封面 / 等待 / 上传中 / 过大 / 失败 */
export type BoardStatus =
  | "preparing"
  | "pending"
  | "assigned"
  | "uploading"
  | "oversized"
  | "success"
  | "failed";

/** GET /api/tasks 返回的看板行，上传中会叠 ProgressHub 的字节与速度 */
export interface BoardTask {
  id: number;
  node_id?: string | null;
  file_name: string;
  file_size: number;
  folder_name: string | null;
  status: BoardStatus;
  assigned_worker: string | null;
  platform: string;
  dest_id: string;
  dest_name?: string | null;
  retry_count: number;
  max_retries: number;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  percent: number;
  current: number;
  total: number;
  speed_bps: number;
  eta_seconds: number;
  stage: ProgressStage | null;
  message: string;
  /** 过大视频能否切片。压缩包为 false。 */
  sliceable: boolean;
  /** idle / queued / cutting / released / uploading / failed / blocked */
  slice_phase: "idle" | "queued" | "cutting" | "released" | "uploading" | "failed" | "blocked";
  /** 按时长平均切时的最少段数。不能再少。 */
  slice_min_parts: number | null;
  /** 切片分段序号。普通任务和源文件为 null。 */
  part_index: number | null;
  /** 切片总段数。 */
  part_count: number | null;
}

export interface BoardCounts {
  preparing: number;
  pending: number;
  assigned: number;
  uploading: number;
  oversized: number;
  failed: number;
  success: number;
  success_today: number;
}

export interface BoardSnapshot {
  items: BoardTask[];
  counts: BoardCounts;
}

// ── Worker 节点相关类型 ─────────────────────────────────────────

/** Worker 运行时状态快照（由后端定周期轮询提供） */
export interface WorkerSnapshot {
  /** Session 标识名称（文件名无后缀） */
  name: string;
  /** Telegram 账号用户名（带 @，若未设置则为 null） */
  username: string | null;
  /** bot、user 或 unknown。旧快照可能没有这个字段。 */
  kind?: "bot" | "user" | "unknown" | string;
  /** 个人号是否已加入上传队列。机器人始终视为在队列里。 */
  upload?: boolean;
  /** 个人号是否被关掉。关掉后不连接。 */
  closed?: boolean;
  /** 管理员手动启用状态：true=启用, false=禁用 */
  enabled: boolean;
  /** 底层 Telethon 客户端连接并正在轮询：true=活跃运行中 */
  running: boolean;
  /** 是否允许接单：若处于限流或即将重启则为 false */
  accepting: boolean;
  /** 当前 FloodWait 限流倒计时剩余秒数（0 表示无限制） */
  flood_wait_seconds: number;
  /** 该 Worker 内部队列等待分配的任务数 */
  queue_size: number;
  /** 该 Worker 当前并发正在传输中的任务数 */
  in_flight: number;
  /** 轮换打开时：active 当班，closing 交班，resting 休息，standby 候班，off 未参与。 */
  duty?: "off" | "active" | "closing" | "resting" | "standby" | string;
  /** 休息剩余秒数。不在休息时为 0。 */
  duty_rest_seconds?: number;
  /** 是否正处于网络断线自动重连循环中 */
  reconnecting: boolean;
  /** 当前已尝试的重连次数 */
  reconnect_attempt: number;
  /** 最大允许重连上限 */
  reconnect_max: number;
  /** 下次重连退避等待秒数 */
  reconnect_wait_seconds: number;
  /** 最近一次连接异常报错详细信息 */
  reconnect_error: string;
}

// ── 上传配置 (upload.toml) 相关类型 ────────────────────────────

/** 视频封面生成模式：关闭 | 提取第一帧 | 生成时间轴网格缩略图 */
export type PreviewMode = "off" | "first_frame" | "grid";

/** 上传成功后本地原视频文件的处理策略：保留 | 直接删除 | 移动到归档目录 */
export type AfterSuccess = "keep" | "delete" | "move_to_archive";

/** 分目录上传目标。topic_enabled 为 null 时跟随全局话题开关 */
export interface ChatAliasItem {
  chat_id: number;
  alias: string;
  title: string;
}

export interface DriveFolderItem {
  folder_id: string;
  name: string;
}

export interface FolderRouteItem {
  name: string;
  path: string;
  chat_id: number;
  topic_enabled: boolean | null;
  enabled: boolean;
  platform?: string;
  dest_id?: string;
  /** null 跟随上一级。空字符串表示这个目录不要说明。 */
  caption_template: string | null;
  /** null 跟随上一级。 */
  preview: PreviewMode | null;
  /** null 跟随全局。网格规格，如 "3x5", "4x3", "3x3" 等 */
  grid_layout?: string | null;
  /** null 跟随上一级。off 不用话题，auto 按文件夹名，fixed 使用 topic_id。 */
  topic_mode: "off" | "auto" | "fixed" | null;
  topic_id: number | null;
  auto_blocked?: boolean;
  /** 0 表示不额外等待。直播目录可设 180，大小连续安静这么多秒再入库。 */
  settle_delay_seconds?: number;
}

export interface UnmatchedFile {
  id: number;
  file_path: string;
  file_name: string;
  folder_name: string | null;
  file_size: number;
  discovered_at: string | null;
}

/** 监听目录健康诊断信息 */
export interface ObserverPathInfo {
  /** 目录绝对或相对路径 */
  path: string;
  /** 目录是否存在且进程具备读取写入权限 */
  ok: boolean;
  /** 若不可用时的原因描述（如目录不存在） */
  error: string;
}

/** 物理根路径配置与启用状态 */
export interface ObserverRootItem {
  path: string;
  enabled: boolean;
  ok: boolean;
  error: string;
}

export interface FsRouteInfo {
  matched: boolean;
  is_explicit: boolean;
  is_inherited?: boolean;
  inherited_from?: string;
  platform?: string;
  dest_id?: string;
  dest_name?: string;
  chat_id?: number;
  topic_enabled?: boolean;
  name?: string;
  enabled?: boolean;
  preview?: string | null;
  grid_layout?: string | null;
  auto_blocked?: boolean;
}

export interface FsNode {
  path: string;
  name: string;
  is_dir: boolean;
  has_children: boolean;
  exists?: boolean;
  is_root?: boolean;
  size?: number;
  ext?: string;
  supported_ext?: boolean;
  current_route?: FsRouteInfo;
  task_status?: "not_ingested" | "pending" | "preparing" | "uploading" | "oversized" | "success" | "failed" | "unmatched" | string;
  task_id?: number;
  task_error?: string | null;
}

/** upload.toml 对应的完整配置负载 */
export interface UploadConfig {
  /** 服务端配置版本。保存时原样带回，不一致则 409。 */
  revision?: number;
  /** oldest 入库顺序，natural 自然排序，created 创建时间，smallest 文件大小。 */
  schedule_order?: "oldest" | "natural" | "created" | "smallest";
  /** 全局自动监控总开关（L1） */
  watch_enabled?: boolean;
  /** Telegram 目标频道或群组 chat_id（通常以 -100 开头） */
  chat_id: number;
  /** 各物理根路径独立启停配置（L2，主定义源） */
  observer_roots: ObserverRootItem[];
  /** 兼容旧版或计算派生的监听目录路径数组 */
  observer_paths?: string[];
  /** 后端诊断返回的监听目录状态详情 */
  observer_path_infos?: ObserverPathInfo[];
  /** 封面缓存临时目录 */
  page_dir: string;
  /** 归档目录路径（当 after_success 为 move_to_archive 时生效） */
  archive_dir: string;
  /** 封面生成模式 */
  preview: PreviewMode;
  /** 网格预览图规格，如 "3x5", "4x3", "3x3", "4x4", "2x4" */
  grid_layout?: string;
  /** 小图右下角是否显示时间戳 */
  grid_timestamp?: boolean;
  /** 顶部是否显示视频信息横幅 */
  grid_metadata?: boolean;
  /** 路由都没写说明时使用。空字符串表示不写说明。 */
  caption_template: string;
  /** 是否自动在群组论坛（Forum）中按文件名/特征创建新 Topic */
  topic_creation_enabled: boolean;
  /** 上传成功后的本地文件处理动作 */
  after_success: AfterSuccess;
  /** 新发现的超过 2GB 视频按最少段数自动切片 */
  auto_slice: boolean;
  /** 单个 Session 允许的最大并行上传流数量 */
  concurrency: number;
  /** 单个任务上传失败最大重试次数 */
  max_retries: number;
  /** 单文件上传最长超时时间（秒，防网络挂死） */
  upload_timeout_seconds: number;
  /** 任务被 Worker 抢占后最长未开工超时（秒） */
  assigned_timeout_seconds: number;
  /** 新增文件写稳等待时间（秒，防止文件写入未完成就提前开传） */
  stable_timeout_seconds: number;
  /** 监听的文件后缀扩展名（如 mp4, mkv 等，留空表示不限制） */
  watch_extensions: string[];
  /** 目录 → 群/频道路由，未命中则用 chat_id */
  routes: FolderRouteItem[];
  chats: ChatAliasItem[];
  drive_folders: DriveFolderItem[];
  /** 机器人轮换。缺省时后端按关闭处理。 */
  bot_duty_enabled?: boolean;
  bot_duty_active?: number;
  bot_duty_shift_seconds?: number;
  bot_duty_rest_seconds?: number;
  /** 上传引擎调优参数（单表驱动） */
  engine?: Record<string, string | number>;
  engine_schema?: EngineParamSpec[];
}

export interface EngineParamOption {
  value: string;
  label: string;
}

export interface EngineParamSpec {
  key: string;
  kind: "int" | "select";
  default: string | number;
  group: string;
  group_label: string;
  label: string;
  description: string;
  unit: string;
  min: number | null;
  max: number | null;
  options: EngineParamOption[];
  warning: string;
}

/** 机器人轮换的当前配置和这一班的状态。 */
export interface BotDutyStatus {
  enabled: boolean;
  active_count: number;
  shift_seconds: number;
  rest_seconds: number;
  phase: "off" | "active" | "closing" | "waiting" | string;
  shift_remaining_seconds: number;
  active: string[];
  next_rest_seconds: number;
  clock_started: boolean;
}

// ── Session 授权登录交互类型 ───────────────────────────────────

/** Session 登录模式：Telegram Bot 凭证登录 | 手机号短信/客户端验证码登录 */
export type SessionMode = "bot" | "user" | "qr";

export interface SessionAccount {
  name: string;
  kind: "bot" | "user" | "unknown";
  username: string;
}

/** Session 登录握手与交互步进结果状态机 */
export interface SessionLoginResult {
  /** 当前登录全流程是否已成功完结 */
  done: boolean;
  /** 下一步需要客户端提交的内容：输入验证码(code) | 输入二步验证密码(password) | 已完成(done) */
  step: "code" | "password" | "done" | "qr";
  /** 当前登录会话在服务端的暂存标识 ID */
  login_id: string | null;
  /** 成功登录后获取到的账号名/Session 标识名 */
  name: string | null;
  /** 成功登录后账号的 @username */
  username: string | null;
  /** 当前账号是否为 Bot 机器人账号 */
  is_bot: boolean;
  /** 若要求绑定群组，群组发送权限验证是否通过（null 表示未执行绑定） */
  group_ok: boolean | null;
  /** 群组校验失败时的详细原因（如：不是群管理员无法发帖） */
  group_error: string | null;
  /** 服务端返回的引导操作提示文本 */
  message: string;
  /** 二维码登录链接，tg://login?token= */
  qr_url?: string;
  /** 二维码 PNG 的 base64 */
  qr_image?: string;
  /** 这张二维码还剩多少秒，由服务端按 Telegram 的过期时间计算 */
  qr_expires_in?: number;
}

/** 现有 Session 元数据信息（用于添加弹窗展示与默认群组预填） */
export interface SessionMeta {
  /** 当前服务器本地 sessions/ 目录下已持久化的 session 文件名列表 */
  items: string[];
  accounts: SessionAccount[];
  /** 默认绑定的目标群组 chat_id（来自配置） */
  default_group_id: number | null;
  /** 当前进程是否已配置 Telegram API_ID 与 API_HASH */
  api_configured: boolean;
}

export type VersionStatus = "latest" | "staging" | "update" | "dev";

/** 系统版本与远程更新信息（用于前端展示状态灯与更新提示） */
export interface SystemVersionInfo {
  current_version: string;
  remote_version: string | null;
  has_update: boolean;
  channel: "latest" | "staging";
  status: VersionStatus;
  commit_message: string;
  commit_url: string;
  checked_at?: number;
}

// ── 手动投递相关类型 ───────────────────────────────────────────

export interface ManualDispatchPayload {
  file_paths?: string[];
  file_path?: string;
  chat_id?: number | null;
  topic_id?: number | null;
  caption?: string | null;
  after_success?: string | null;
  need_preview?: boolean | null;
}

export interface ManualDispatchItemResult {
  ok: boolean;
  task_id?: number;
  file_path?: string;
  reason?: string;
  target_chat_id?: number;
  target_topic_id?: number | null;
}

export interface ManualDispatchResult {
  ok: boolean;
  total: number;
  dispatched_count: number;
  skipped_count: number;
  dispatched: ManualDispatchItemResult[];
  skipped: ManualDispatchItemResult[];
}


