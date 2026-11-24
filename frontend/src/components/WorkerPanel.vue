<script setup lang="ts">
/**
 * @file WorkerPanel.vue
 * @description Worker 节点管理面板 (Worker Panel)
 *
 * 核心功能：
 * 1. 【1 秒轻量轮询】：定周期获取所有活跃 Session Worker 的网络与排队状态快照；
 * 2. 【数据向上传递】：获取快照后自动向父组件派发 `updateWorkers` 事件，驱动顶部遥测大盘；
 * 3. 【高阶微徽标 (Micro-Badges)】：
 *    - 上传中（脉冲绿光）、空闲就绪（常亮薄荷绿）、限流/重连（琥珀呼吸光）、停接/异常（红色）、禁用（灰色）；
 * 4. 【生命周期控制】：支持单节点热禁用、热恢复、以及物理销毁 Session 文件（带安全警示确认窗）。
 */

import { computed, onActivated, onDeactivated, onMounted, onUnmounted, reactive, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  closeUserAccount,
  deleteWorker,
  disableWorker,
  enableWorker,
  fetchWorkerPanel,
  joinUserUpload,
  leaveUserUpload,
  normalizeDuty,
  openUserAccount,
  saveBotDuty,
} from "../api";
import { refreshSessionAccounts, reloadSessionAccounts, useSessionAccounts } from "../composables/useSessionAccounts";
import type { BotDutyStatus, WorkerSnapshot } from "../types";
import { t } from "../i18n";

// ── 事件派发 ───────────────────────────────────────────────────

const emit = defineEmits<{
  /** 触发打开添加 Session 模态框 */
  add: [];
  /** 向父组件派发最新的 Worker 快照列表 */
  updateWorkers: [workers: WorkerSnapshot[]];
}>();

// ── 响应式状态 ─────────────────────────────────────────────────

/** 当前加载的 Worker 节点状态快照列表 */
const workers = ref<WorkerSnapshot[]>([]);

function kindOf(worker: WorkerSnapshot): string {
  return worker.kind || accounts.value.find((item) => item.name === worker.name)?.kind || "";
}

const userAccounts = computed(() => workers.value.filter((worker) => kindOf(worker) === "user"));
const uploadWorkers = computed(() =>
  workers.value.filter((worker) => kindOf(worker) !== "user" || worker.upload),
);
const { accounts } = useSessionAccounts();

/** 轮询异常错误提示 */
const error = ref("");

/** 轮询定时器 ID */
let timer = 0;
let workerFlight: Promise<void> | null = null;
let active = false;
let sessionsLoaded = false;

/** 当前正在执行异步操作（启用/禁用/删除）的 Worker 名称，用于呈现按钮 loading 状态 */
const busyName = ref("");

interface DutyForm {
  enabled: boolean;
  activeCount: number;
  shiftMinutes: number;
  restMinutes: number;
}

function clampInt(value: number, low: number, high: number, fallback: number): number {
  if (!Number.isFinite(value)) return fallback;
  return Math.min(high, Math.max(low, Math.floor(value)));
}

function formFromDuty(duty: BotDutyStatus): DutyForm {
  return {
    enabled: duty.enabled,
    activeCount: duty.active_count,
    shiftMinutes: clampInt(Math.round(duty.shift_seconds / 60), 0, 1440, 8),
    restMinutes: clampInt(Math.round(duty.rest_seconds / 60), 0, 1440, 8),
  };
}

function cleanDutyForm(form: DutyForm): DutyForm {
  return {
    enabled: form.enabled,
    activeCount: clampInt(form.activeCount, 1, 64, 3),
    shiftMinutes: clampInt(form.shiftMinutes, 0, 1440, 8),
    restMinutes: clampInt(form.restMinutes, 0, 1440, 8),
  };
}

function sameDutyForm(left: DutyForm, right: DutyForm): boolean {
  const a = cleanDutyForm(left);
  const b = cleanDutyForm(right);
  return a.enabled === b.enabled && a.activeCount === b.activeCount && a.shiftMinutes === b.shiftMinutes && a.restMinutes === b.restMinutes;
}

const dutyForm = reactive<DutyForm>({ enabled: false, activeCount: 3, shiftMinutes: 8, restMinutes: 8 });
const dutySaved = ref<DutyForm>({ enabled: false, activeCount: 3, shiftMinutes: 8, restMinutes: 8 });
const dutyStatus = ref<BotDutyStatus>(normalizeDuty(undefined));
const dutySaving = ref(false);
const dutyReady = ref(false);
const dutyDirty = computed(() => dutyReady.value && !sameDutyForm(dutyForm, dutySaved.value));

// ── 数据拉取与轮询 ─────────────────────────────────────────────

function fetchWorkerSnapshot(): Promise<void> {
  if (workerFlight) return workerFlight;
  const pending = (async () => {
    try {
      const panel = await fetchWorkerPanel();
      workers.value = panel.items;
      dutyStatus.value = panel.duty;
      if (!dutyDirty.value) {
        const next = formFromDuty(panel.duty);
        Object.assign(dutyForm, next);
        dutySaved.value = next;
        dutyReady.value = true;
      }
      emit("updateWorkers", workers.value);
      error.value = "";
    } catch {
      error.value = t("workers.loadFailed");
    } finally {
      workerFlight = null;
    }
  })();
  workerFlight = pending;
  return pending;
}

/** 操作完成后重新读取。若有一轮还在飞，等它结束再读，避免拿到操作前的快照。 */
async function reloadWorkers(): Promise<void> {
  const pending = workerFlight;
  if (pending) await pending;
  await fetchWorkerSnapshot();
}

function loadSessionLabels(): void {
  if (sessionsLoaded) return;
  void refreshSessionAccounts()
    .then(() => {
      sessionsLoaded = true;
    })
    .catch(() => undefined);
}

function start(): void {
  if (active) return;
  active = true;
  loadSessionLabels();
  void fetchWorkerSnapshot();
  timer = window.setInterval(() => {
    if (workerFlight) return;
    void fetchWorkerSnapshot();
  }, 1000);
}

function stop(): void {
  if (!active) return;
  active = false;
  window.clearInterval(timer);
  timer = 0;
}

onMounted(start);
onActivated(start);
onDeactivated(stop);
onUnmounted(stop);

// ── 状态文本与样式映射 ─────────────────────────────────────────

/**
 * 计算 Worker 当前状态的人类可读中文说明
 */
function userStatus(worker: WorkerSnapshot): string {
  if (worker.closed) return t("workers.closed");
  if (worker.upload) return statusLabel(worker);
  return t("workers.resident");
}

function accountKind(name: string): string {
  // 从 session 元数据中查找 Worker 是个人号、Bot 还是未知类型。
  const kind = accounts.value.find((item) => item.name === name)?.kind;
  if (kind === "bot") return "Bot";
  if (kind === "user") return t("workers.user");
  return "";
}

const botCount = computed(
  () => workers.value.filter((worker) => kindOf(worker) === "bot" && worker.enabled).length,
);
const dutyCoversAll = computed(
  () => dutyForm.enabled && botCount.value > 0 && cleanDutyForm(dutyForm).activeCount >= botCount.value,
);

function formatSpan(total: number): string {
  const seconds = Math.max(0, Math.round(total));
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  if (minutes <= 0) return t("workers.dutySeconds", { seconds: rest });
  if (rest === 0) return t("workers.dutyMinutesOnly", { minutes });
  return t("workers.dutyMinutesSeconds", { minutes, seconds: rest });
}

const dutyLive = computed(() => {
  const duty = dutyStatus.value;
  if (!duty.enabled) return "";
  const names = duty.active.join(t("common.listSep"));
  if (duty.phase === "closing") return t("workers.dutyLiveClosing", { names });
  if (duty.phase === "waiting") {
    if (duty.next_rest_seconds > 0) {
      return t("workers.dutyLiveWaiting", { time: formatSpan(duty.next_rest_seconds) });
    }
    return t("workers.dutyLiveWaitingNow");
  }
  if (duty.phase === "active") {
    if (!duty.clock_started) return t("workers.dutyLiveIdle", { names });
    return t("workers.dutyLiveActive", { names, time: formatSpan(duty.shift_remaining_seconds) });
  }
  return "";
});

function dutyChip(worker: WorkerSnapshot): string {
  if (!dutyStatus.value.enabled || kindOf(worker) !== "bot") return "";
  if (worker.duty === "active") return t("workers.dutyOn");
  if (worker.duty === "closing") return t("workers.dutyClosing");
  if (worker.duty === "resting") {
    return t("workers.dutyResting", { time: formatSpan(worker.duty_rest_seconds || 0) });
  }
  if (worker.duty === "standby") return t("workers.dutyStandby");
  return "";
}

async function saveDuty(): Promise<void> {
  const next = cleanDutyForm(dutyForm);
  Object.assign(dutyForm, next);
  dutySaving.value = true;
  try {
    const saved = await saveBotDuty({
      enabled: next.enabled,
      active_count: next.activeCount,
      shift_seconds: next.shiftMinutes * 60,
      rest_seconds: next.restMinutes * 60,
    });
    dutyStatus.value = saved;
    const applied = formFromDuty(saved);
    Object.assign(dutyForm, applied);
    dutySaved.value = applied;
    dutyReady.value = true;
    ElMessage.success(t("workers.dutySaved"));
    await reloadWorkers();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.dutySaveFailed"));
  } finally {
    dutySaving.value = false;
  }
}

function statusLabel(worker: WorkerSnapshot): string {
  if (!worker.enabled) {
    return t("workers.disabled");
  }
  if (worker.reconnecting) {
    const wait = worker.reconnect_wait_seconds > 0 ? ` ${worker.reconnect_wait_seconds}s` : "";
    return t("workers.reconnect", {
      attempt: worker.reconnect_attempt,
      max: worker.reconnect_max,
      wait,
    });
  }
  if (worker.flood_wait_seconds > 0) {
    return t("workers.flood", { seconds: worker.flood_wait_seconds });
  }
  if (!worker.running || !worker.accepting) {
    return t("workers.hold");
  }
  if (worker.in_flight > 0) {
    return t("workers.uploading");
  }
  return t("workers.idle");
}

/**
 * 映射 Worker 状态到具体的样式枚举（用于控制微徽标背景色与圆点呼吸动画）
 */
function statusKey(worker: WorkerSnapshot): "disabled" | "reconnecting" | "flood" | "stopped" | "uploading" | "idle" {
  if (!worker.enabled) return "disabled";
  if (worker.reconnecting) return "reconnecting";
  if (worker.flood_wait_seconds > 0) return "flood";
  if (!worker.running || !worker.accepting) return "stopped";
  if (worker.in_flight > 0) return "uploading";
  return "idle";
}

// ── Worker 节点生命周期动作 ────────────────────────────────────

/** 禁用指定 Worker */
async function onDisable(name: string): Promise<void> {
  busyName.value = name;
  try {
    await disableWorker(name);
    ElMessage.success(t("workers.disabledToast", { name }));
    await reloadWorkers();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.disableFailed"));
  } finally {
    busyName.value = "";
  }
}

/** 启用指定 Worker */
async function onEnable(name: string): Promise<void> {
  busyName.value = name;
  try {
    await enableWorker(name);
    ElMessage.success(t("workers.enabledToast", { name }));
    await reloadWorkers();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.enableFailed"));
  } finally {
    busyName.value = "";
  }
}

/** 永久删除指定 Worker 凭证文件 */
async function onUserToggle(name: string, closed: boolean): Promise<void> {
  busyName.value = name;
  try {
    if (closed) {
      await openUserAccount(name);
      ElMessage.success(t("workers.openedToast", { name }));
    } else {
      await closeUserAccount(name);
      ElMessage.success(t("workers.closedToast", { name }));
    }
    await reloadWorkers();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.disableFailed"));
  } finally {
    busyName.value = "";
  }
}

async function onUploadToggle(name: string, upload: boolean): Promise<void> {
  busyName.value = name;
  try {
    if (upload) {
      await leaveUserUpload(name);
      ElMessage.success(t("workers.leftToast", { name }));
    } else {
      await joinUserUpload(name);
      ElMessage.success(t("workers.joinedToast", { name }));
    }
    await reloadWorkers();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.enableFailed"));
  } finally {
    busyName.value = "";
  }
}

async function onDelete(name: string): Promise<void> {
  try {
    await ElMessageBox.confirm(
      t("workers.deleteBody", { name }),
      t("workers.deleteTitle", { name }),
      {
        type: "warning",
        confirmButtonText: t("workers.confirmDelete"),
        cancelButtonText: t("common.cancel"),
        confirmButtonClass: "el-button--danger",
      },
    );
  } catch {
    return;
  }

  busyName.value = name;
  try {
    await deleteWorker(name);
    ElMessage.success(t("workers.deleted", { name }));
    await reloadWorkers();
    await reloadSessionAccounts().catch(() => undefined);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("workers.deleteFailed"));
  } finally {
    busyName.value = "";
  }
}
</script>

<template>
  <el-card shadow="never" class="worker-card">
    <template #header>
      <div class="head">
        <div class="title-wrap">
          <span>{{ t("workers.title") }}</span>
          <span v-if="workers.length" class="count-badge">{{ workers.length }}</span>
        </div>
        <el-button type="primary" size="small" @click="emit('add')">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" width="13" height="13" style="margin-right: 4px;">
            <line x1="12" y1="5" x2="12" y2="19"></line>
            <line x1="5" y1="12" x2="19" y2="12"></line>
          </svg>
          {{ t("workers.addShort") }}
        </el-button>
      </div>
    </template>

    <section class="duty">
      <div class="duty-head">
        <div>
          <h3 class="group-title">{{ t("workers.dutyTitle") }}</h3>
          <p class="group-hint">{{ t("workers.dutyHint") }}</p>
        </div>
        <div class="duty-switch">
          <button type="button" class="duty-switch-label" @click="dutyForm.enabled = !dutyForm.enabled">
            {{ t("workers.dutyEnabled") }}
          </button>
          <el-switch v-model="dutyForm.enabled" :aria-label="t('workers.dutyEnabled')" />
        </div>
      </div>
      <div class="duty-grid">
        <label>
          <span>{{ t("workers.dutyActive") }}</span>
          <input v-model.number="dutyForm.activeCount" type="number" min="1" max="64" step="1" />
          <span>{{ t("workers.dutyActiveUnit") }}</span>
        </label>
        <label>
          <span>{{ t("workers.dutyShift") }}</span>
          <input v-model.number="dutyForm.shiftMinutes" type="number" min="0" max="1440" step="1" />
          <span>{{ t("workers.dutyMinutes") }}</span>
        </label>
        <label>
          <span>{{ t("workers.dutyRest") }}</span>
          <input v-model.number="dutyForm.restMinutes" type="number" min="0" max="1440" step="1" />
          <span>{{ t("workers.dutyMinutes") }}</span>
        </label>
      </div>
      <p v-if="dutyCoversAll" class="duty-warn">{{ t("workers.dutyCoversAll") }}</p>
      <div class="duty-foot">
        <p v-if="dutyLive" class="duty-live">{{ dutyLive }}</p>
        <span v-else></span>
        <el-button size="small" type="primary" :disabled="!dutyDirty" :loading="dutySaving" @click="saveDuty">
          {{ t("workers.dutySave") }}
        </el-button>
      </div>
    </section>

    <!-- 错误异常提示 -->
    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon />

    <!-- 空状态：尚未挂载任何 Telegram Session 凭证 -->
    <div v-else-if="!workers.length" class="empty-state">
      <div class="empty-icon">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" width="26" height="26">
          <rect x="2" y="7" width="20" height="14" rx="2" ry="2"/>
          <path d="M16 21V5a2 2 0 00-2-2h-4a2 2 0 00-2 2v16"/>
        </svg>
      </div>
      <p class="empty-title">{{ t("workers.emptyTitle") }}</p>
      <p class="empty-desc">{{ t("workers.emptyDesc") }}</p>
    </div>

    <!-- Worker 节点卡片列表 -->
    <div v-else class="split">
      <section class="group">
        <h3 class="group-title">{{ t("workers.usersTitle") }}</h3>
        <p class="group-hint">{{ t("workers.usersHint") }}</p>
        <p v-if="!userAccounts.length" class="group-empty">{{ t("workers.usersEmpty") }}</p>
        <div v-else class="list">
          <div v-for="worker in userAccounts" :key="worker.name" class="item">
            <div class="row">
              <div class="worker-info">
                <strong class="worker-name">{{ worker.name }}</strong>
                <span class="kind">{{ t("workers.user") }}</span>
                <span v-if="worker.username" class="user">@{{ worker.username }}</span>
              </div>
              <div class="status-badge" :class="worker.closed ? 'disabled' : 'idle'">
                <span class="status-dot" :class="worker.closed ? 'disabled' : 'idle'"></span>
                <span class="status-label">{{ userStatus(worker) }}</span>
              </div>
            </div>
            <div class="actions">
              <el-button
                size="small"
                :loading="busyName === worker.name"
                @click="onUserToggle(worker.name, Boolean(worker.closed))"
              >
                {{ worker.closed ? t("workers.open") : t("workers.closeAccount") }}
              </el-button>
              <el-button
                v-if="!worker.closed"
                size="small"
                type="primary"
                plain
                :loading="busyName === worker.name"
                @click="onUploadToggle(worker.name, Boolean(worker.upload))"
              >
                {{ worker.upload ? t("workers.leave") : t("workers.join") }}
              </el-button>
              <el-button size="small" type="danger" plain :loading="busyName === worker.name" @click="onDelete(worker.name)">
                {{ t("workers.delete") }}
              </el-button>
            </div>
          </div>
        </div>
      </section>

      <section class="group">
        <h3 class="group-title">{{ t("workers.botsTitle") }}</h3>
        <p class="group-hint">{{ t("workers.botsHint") }}</p>
        <p v-if="!uploadWorkers.length" class="group-empty">{{ t("workers.emptyTitle") }}</p>
        <div v-else class="list">
      <div v-for="worker in uploadWorkers" :key="worker.name" class="item">
        <div class="row">
          <div class="worker-info">
            <strong class="worker-name">{{ worker.name }}</strong>
            <span v-if="accountKind(worker.name)" class="kind">{{ accountKind(worker.name) }}</span>
            <span v-if="worker.username" class="user">@{{ worker.username }}</span>
          </div>

          <div class="badges">
          <span v-if="dutyChip(worker)" class="duty-chip" :class="worker.duty">{{ dutyChip(worker) }}</span>
          <!-- 自定义精密状态微徽标 (带呼吸光点) -->
          <div class="status-badge" :class="statusKey(worker)">
            <span class="status-dot" :class="statusKey(worker)"></span>
            <span class="status-label">{{ statusLabel(worker) }}</span>
          </div>
          </div>
        </div>

        <!-- 队列与并发在传数据格 -->
        <div class="metrics-grid">
          <div class="metric-cell">
            <span class="m-label">{{ t("workers.queue") }}</span>
            <span class="m-val">{{ worker.queue_size }}</span>
          </div>
          <div class="metric-divider"></div>
          <div class="metric-cell">
            <span class="m-label">{{ t("workers.inflight") }}</span>
            <span class="m-val" :class="{ 'm-active': worker.in_flight > 0 }">{{ worker.in_flight }}</span>
          </div>
        </div>

        <!-- 重连异常原因报错 -->
        <div v-if="worker.reconnecting && worker.reconnect_error" class="err">
          {{ worker.reconnect_error }}
        </div>

        <!-- 操作按钮工具栏 -->
        <div class="actions">
          <el-button
            v-if="worker.enabled"
            size="small"
            :loading="busyName === worker.name"
            @click="onDisable(worker.name)"
          >
            {{ t("workers.disable") }}
          </el-button>
          <el-button
            v-else
            size="small"
            type="primary"
            plain
            :loading="busyName === worker.name"
            @click="onEnable(worker.name)"
          >
            {{ t("workers.enable") }}
          </el-button>
          <el-button
            size="small"
            type="danger"
            plain
            :loading="busyName === worker.name"
            @click="onDelete(worker.name)"
          >
            {{ t("workers.delete") }}
          </el-button>
        </div>
      </div>
        </div>
      </section>
    </div>
  </el-card>
</template>

<style scoped>
.duty {
  margin-bottom: 16px;
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md, 10px);
  background: #f8faf8;
}

.duty-head,
.duty-foot,
.duty-switch,
.badges {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  align-items: center;
  gap: 8px;
}

.duty-head {
  justify-content: space-between;
  align-items: flex-start;
}

.duty-switch {
  flex: none;
  color: var(--text-secondary);
  font-size: 12px;
}

.duty-switch-label {
  padding: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  cursor: pointer;
}

.duty-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 14px;
  margin-top: 10px;
}

.duty-grid label {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--text-secondary);
  font-size: 12px;
}

.duty-grid input {
  width: 68px;
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm, 6px);
  background: #fff;
  color: var(--text);
  font: inherit;
  font-variant-numeric: tabular-nums;
}

.duty-warn,
.duty-live {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.45;
}

.duty-warn {
  color: var(--warn, #d98324);
}

.duty-live {
  margin: 0;
  color: var(--text-secondary);
}

.duty-foot {
  justify-content: space-between;
  align-items: center;
  margin-top: 10px;
}

.duty-chip {
  padding: 3px 8px;
  border-radius: var(--radius-sm, 6px);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12px;
  font-weight: 500;
  white-space: nowrap;
}

.duty-chip.resting,
.duty-chip.standby,
.duty-chip.closing {
  background: #fdf5ea;
  color: var(--warn, #d98324);
}

.group {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.group + .group {
  margin-top: 18px;
}

.group-title {
  margin: 0;
  font-size: 14px;
}

.group-hint,
.group-empty {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.split {
  display: flex;
  flex-direction: column;
}

.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}

.title-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
}

.count-badge {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
  background: var(--hover);
  padding: 1.5px 8px;
  border-radius: var(--radius-full, 9999px);
}

.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 36px 16px;
  text-align: center;
}

.empty-icon {
  width: 44px;
  height: 44px;
  border-radius: var(--radius-full, 9999px);
  background: #f0f5f2;
  color: #799480;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 12px;
}

.empty-title {
  margin: 0 0 4px;
  font-size: 13.5px;
  font-weight: 500;
  color: var(--text);
}

.empty-desc {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}


.list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

@media (max-width: 860px) {
  .duty-head,
  .duty-foot {
    flex-direction: column;
    align-items: stretch;
  }

  .duty-grid input {
    width: 72px;
    min-height: 36px;
  }

  .worker-card {
    border-radius: var(--radius-lg, 14px) !important;
  }

  .list {
    flex-direction: column;
    overflow: visible;
  }

  .item {
    min-width: 100%;
    padding: 12px 14px;
  }

  .actions {
    display: flex;
    gap: 8px;
  }

  .actions :deep(.el-button) {
    flex: 1;
    min-height: 44px;
  }
}

.item {
  padding: 12px 14px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md, 10px);
  background: #ffffff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.02);
  transition: border-color 0.2s, box-shadow 0.2s;
}

.item:hover {
  border-color: rgba(0, 0, 0, 0.12);
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.04);
}

.row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 10px;
}

.worker-info {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.kind {
  margin-left: 6px;
  padding: 1.5px 7px;
  border-radius: var(--radius-full, 9999px);
  background: var(--accent-soft);
  color: var(--accent);
  font-size: 12px;
  font-weight: 500;
}

.worker-name {
  font-size: 14.5px;
  color: var(--text);
  font-weight: 600;
}

.user {
  color: var(--text-secondary);
  font-size: 12.5px;
}

/* ── 微徽标 (Micro-Badge) ── */
.status-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 8px;
  border-radius: var(--radius-sm, 6px);
  font-size: 12px;
  font-weight: 500;
  background: #f4f7f5;
  color: var(--text-secondary);
}

.status-dot {
  width: 6px;
  height: 6px;
  border-radius: var(--radius-full, 9999px);
}

.status-badge.idle .status-dot {
  background: var(--ok);
}

.status-badge.uploading {
  background: var(--accent-soft);
  color: var(--accent);
}

.status-badge.uploading .status-dot {
  background: var(--accent);
  animation: pulse-glow 2s infinite ease-in-out;
}

.status-badge.reconnecting,
.status-badge.flood {
  background: #fdf5ea;
  color: var(--warn);
}

.status-badge.reconnecting .status-dot,
.status-badge.flood .status-dot {
  background: var(--warn);
  animation: pulse-glow-warn 2s infinite ease-in-out;
}

.status-badge.stopped {
  background: #fdf2f2;
  color: var(--bad);
}

.status-badge.stopped .status-dot {
  background: var(--bad);
}

.status-badge.disabled .status-dot {
  background: #b5c2b7;
}

/* ── 指标小栅格 ── */
.metrics-grid {
  display: flex;
  align-items: center;
  margin-top: 10px;
  padding: 6px 10px;
  background: #f8faf8;
  border-radius: var(--radius-sm, 6px);
  border: 1px solid var(--border-light);
}

.metric-cell {
  flex: 1;
  display: flex;
  align-items: baseline;
  justify-content: space-between;
}

.metric-divider {
  width: 1px;
  height: 14px;
  background: var(--border);
  margin: 0 12px;
}

.m-label {
  font-size: 12px;
  color: var(--text-secondary);
}

.m-val {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text);
  font-variant-numeric: tabular-nums;
}

.m-val.m-active {
  color: var(--accent);
}

.err {
  margin-top: 6px;
  padding: 5px 8px;
  background: #fdf5f5;
  border-radius: var(--radius-sm, 6px);
  color: var(--bad);
  font-size: 12px;
  word-break: break-all;
}

.actions {
  margin-top: 10px;
  display: flex;
  gap: 8px;
}
</style>
