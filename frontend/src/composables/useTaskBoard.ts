/**
 * 看板数据：约 4 秒轮询进行中的任务，失败和过大另按页拉取。
 * 字节、百分比、速度只跟 SSE。轮询带回的更旧进度不覆盖界面。
 * 切片换段看 part_index，不解析中文说明。
 */
import { computed, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from "vue";
import { authRequired, fetchBoardTasks, fetchStatusPage, openProgressStream } from "../api";
import { mergeLiveBytes } from "../boardProgress";
import type { BoardCounts, BoardTask, UploadProgress } from "../types";
import { t } from "../i18n";

const EMPTY_COUNTS: BoardCounts = {
  preparing: 0,
  pending: 0,
  assigned: 0,
  uploading: 0,
  oversized: 0,
  failed: 0,
  success: 0,
  success_today: 0,
};

export function useTaskBoard() {
  const items = ref<BoardTask[]>([]);
  const counts = ref<BoardCounts>({ ...EMPTY_COUNTS });
  const nodeId = ref<string | null>(null);
  const failedPage = ref(1);
  const oversizedPage = ref(1);
  const failedTotal = ref(0);
  const oversizedTotal = ref(0);
  const pageSize = 50;
  let initialStatusLoaded = false;
  const ghosts = new Map<number, { task: BoardTask; hideAt: number }>();

  let pollTimer = 0;
  let ghostTimer = 0;
  let reconnectTimer = 0;
  let reconnectAttempts = 0;
  let rafId = 0;
  let rafUsesTimeout = false;
  let openingStream = false;
  let stopAuthWatch: (() => void) | null = null;
  let source: EventSource | null = null;
  let boardFlight = false;
  let refreshAgain = false;
  let live = false;
  const pendingProgress = new Map<number, UploadProgress>();
  const sseUpdatedAt = new Map<number, number>();

  const inFlightCount = computed(
    () =>
      items.value.filter(
        (item) =>
          (item.status === "assigned" || item.status === "uploading") && item.stage !== "success",
      ).length,
  );

  const queueCount = computed(() => counts.value.preparing + counts.value.pending);
  const successToday = computed(() => counts.value.success_today);
  const successTotal = computed(() => counts.value.success);

  function upsert(task: BoardTask): void {
    // 以任务 ID 合并数据库快照或 SSE 增量，避免替换掉另一来源的字段。
    const index = items.value.findIndex((item) => item.id === task.id);
    if (index >= 0) {
      const next = items.value.slice();
      next[index] = { ...items.value[index], ...task };
      items.value = next;
    } else {
      items.value = [...items.value, task];
    }
  }

  function progressToTask(progress: UploadProgress): BoardTask {
    // 将 SSE 的轻量进度事件补齐为看板可展示的任务模型。
    const failed = progress.stage === "failed";
    return {
      id: progress.task_id,
      file_name: progress.file_name,
      file_size: progress.total > 32 ? progress.total : 0,
      folder_name: null,
      status: failed ? "failed" : "uploading",
      assigned_worker: progress.worker_name,
      platform: "telegram",
      dest_id: "",
      retry_count: 0,
      max_retries: 3,
      error: failed ? progress.message : null,
      created_at: null,
      started_at: null,
      percent: progress.percent,
      current: progress.current,
      total: progress.total,
      speed_bps: progress.speed_bps ?? 0,
      eta_seconds: progress.eta_seconds ?? -1,
      stage: progress.stage,
      message: progress.message,
      sliceable: false,
      slice_phase: "idle",
      slice_min_parts: null,
      part_index: progress.part_index ?? null,
      part_count: progress.part_count ?? null,
    };
  }

  function keepOversized(existing: BoardTask): boolean {
    return existing.status === "oversized";
  }

  function mergePolled(incoming: BoardTask, pollStartedAt: number): BoardTask {
    // 轮询负责状态和列。同一次上传里，实时推流已经写过的进度留在界面上；
    // 若本次轮询在途期间 SSE 又推进了该任务，保留 SSE 的最新状态，防止旧快照回拨。
    const existing = items.value.find((item) => item.id === incoming.id);
    if (!existing) return incoming;
    if ((sseUpdatedAt.get(incoming.id) ?? 0) > pollStartedAt) {
      return existing;
    }
    if (existing.stage == null) return incoming;
    const restarted =
      (existing.status === "pending" || existing.status === "failed") &&
      (incoming.status === "uploading" || incoming.status === "assigned");
    if (restarted) return incoming;
    return {
      ...incoming,
      percent: existing.percent,
      current: existing.current,
      total: existing.total,
      speed_bps: existing.speed_bps,
      eta_seconds: existing.eta_seconds,
      stage: existing.stage,
      message: existing.message,
    };
  }

  function applyProgressBatch(batch: UploadProgress[]): void {
    if (batch.length === 0) return;
    const next = items.value.slice();
    const indexById = new Map(next.map((item, idx) => [item.id, idx]));
    for (const progress of batch) {
      const idx = indexById.get(progress.task_id);
      const existing = idx !== undefined ? next[idx] : undefined;
      let merged: BoardTask | null = null;
      if (!existing) {
        if (progress.stage === "uploading") {
          merged = progressToTask(progress);
        }
      } else {
        merged = mergeLiveBytes(existing, progress);
      }
      if (!merged) continue;
      if (idx !== undefined) {
        next[idx] = merged;
      } else {
        indexById.set(merged.id, next.length);
        next.push(merged);
      }
    }
    items.value = next;
  }

  function cancelScheduledFlush(): void {
    if (!rafId) return;
    if (rafUsesTimeout) {
      window.clearTimeout(rafId);
    } else if (typeof window.cancelAnimationFrame === "function") {
      window.cancelAnimationFrame(rafId);
    }
    rafId = 0;
  }

  function flushPendingProgress(): void {
    rafId = 0;
    if (pendingProgress.size === 0) return;
    const batch = [...pendingProgress.values()];
    pendingProgress.clear();
    applyProgressBatch(batch);
  }

  function scheduleFlush(): void {
    if (rafId) return;
    if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
      rafUsesTimeout = false;
      rafId = window.requestAnimationFrame(flushPendingProgress);
    } else {
      rafUsesTimeout = true;
      rafId = window.setTimeout(flushPendingProgress, 16);
    }
  }

  function enqueueProgress(progress: UploadProgress): void {
    reconnectAttempts = 0;
    sseUpdatedAt.set(progress.task_id, Date.now());
    if (progress.stage === "success" || progress.stage === "failed") {
      pendingProgress.delete(progress.task_id);
      applyProgress(progress);
      return;
    }
    pendingProgress.set(progress.task_id, progress);
    scheduleFlush();
  }

  function applyProgress(progress: UploadProgress): void {
    // 合并实时进度；成功任务短暂保留为 ghost，等待下一次数据库快照确认。
    if (progress.stage === "success") {
      const existing = items.value.find((item) => item.id === progress.task_id);
      if (existing && keepOversized(existing)) return;
      const ghost: BoardTask = {
        ...(existing ?? progressToTask(progress)),
        status: "uploading",
        stage: "success",
        percent: 100,
        speed_bps: 0,
        eta_seconds: -1,
        message: progress.message || t("card.uploaded"),
      };
      ghosts.set(progress.task_id, { task: ghost, hideAt: Date.now() + 4000 });
      upsert(ghost);
      scheduleGhostSweep();
      return;
    }

    if (progress.stage === "failed") {
      ghosts.delete(progress.task_id);
      const existing = items.value.find((item) => item.id === progress.task_id);
      if (existing && keepOversized(existing)) {
        upsert({
          ...existing,
          stage: "failed",
          speed_bps: 0,
          eta_seconds: -1,
          message: progress.message,
          error: progress.message || existing.error,
        });
        return;
      }
      upsert({
        ...(existing ?? progressToTask(progress)),
        status: "failed",
        stage: "failed",
        speed_bps: 0,
        eta_seconds: -1,
        message: progress.message,
        error: progress.message || existing?.error || null,
      });
      return;
    }

    const existing = items.value.find((item) => item.id === progress.task_id);
    if (!existing) {
      if (progress.stage === "uploading") {
        upsert(progressToTask(progress));
      }
      return;
    }

    upsert(mergeLiveBytes(existing, progress));
  }

  async function refresh(): Promise<void> {
    if (authRequired.value) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
    // 上一轮还没回来就记一笔，结束后用最新页码再拉一次。
    if (boardFlight) {
      refreshAgain = true;
      return;
    }
    boardFlight = true;
    const pollStartedAt = Date.now();
    const failedAt = failedPage.value;
    const oversizedAt = oversizedPage.value;
    const activeNode = nodeId.value;
    try {
      const data = await fetchBoardTasks(activeNode);
      const nextCounts = { ...EMPTY_COUNTS, ...data.counts };
      const needFailed = !initialStatusLoaded || nextCounts.failed > 0 || failedAt > 1;
      const needOversized = !initialStatusLoaded || nextCounts.oversized > 0 || oversizedAt > 1;
      const [failed, oversized] = await Promise.all([
        needFailed
          ? fetchStatusPage("failed", failedAt, pageSize, activeNode)
          : Promise.resolve({ items: [] as BoardTask[], total: 0, page: 1, page_size: pageSize }),
        needOversized
          ? fetchStatusPage("oversized", oversizedAt, pageSize, activeNode)
          : Promise.resolve({ items: [] as BoardTask[], total: 0, page: 1, page_size: pageSize }),
      ]);
      initialStatusLoaded = true;
      const failedPages = Math.max(1, Math.ceil(failed.total / pageSize));
      const oversizedPages = Math.max(1, Math.ceil(oversized.total / pageSize));
      if (failedPage.value > failedPages) failedPage.value = failedPages;
      if (oversizedPage.value > oversizedPages) oversizedPage.value = oversizedPages;
      if (failedPage.value !== failedAt || oversizedPage.value !== oversizedAt || nodeId.value !== activeNode) return;
      failedTotal.value = failed.total;
      oversizedTotal.value = oversized.total;
      const combined = [...data.items, ...failed.items, ...oversized.items];
      const byId = new Map(combined.map((item) => [item.id, mergePolled(item, pollStartedAt)]));
      for (const existing of items.value) {
        if (
          !byId.has(existing.id) &&
          (sseUpdatedAt.get(existing.id) ?? 0) > pollStartedAt &&
          (existing.status === "uploading" || existing.status === "failed")
        ) {
          byId.set(existing.id, existing);
        }
      }
      const now = Date.now();
      for (const [id, ghost] of [...ghosts.entries()]) {
        if (now >= ghost.hideAt || byId.has(id)) {
          ghosts.delete(id);
        } else {
          byId.set(id, ghost.task);
        }
      }
      for (const trackedId of [...sseUpdatedAt.keys()]) {
        if (!byId.has(trackedId) && !ghosts.has(trackedId) && !pendingProgress.has(trackedId)) {
          sseUpdatedAt.delete(trackedId);
        }
      }
      items.value = [...byId.values()];
      counts.value = nextCounts;
    } catch {
      // 保留上一帧，避免轮询闪断清空看板
    } finally {
      boardFlight = false;
      if (
        refreshAgain ||
        failedPage.value !== failedAt ||
        oversizedPage.value !== oversizedAt ||
        nodeId.value !== activeNode
      ) {
        refreshAgain = false;
        void refresh();
      }
    }
  }

  function scheduleGhostSweep(): void {
    // 删除已展示完成态的 ghost，避免成功任务永久停留在上传列。
    window.clearTimeout(ghostTimer);
    let soonest = Infinity;
    const now = Date.now();
    for (const [id, ghost] of [...ghosts.entries()]) {
      if (now >= ghost.hideAt) {
        ghosts.delete(id);
        items.value = items.value.filter((item) => item.id !== id);
      } else {
        soonest = Math.min(soonest, ghost.hideAt);
      }
    }
    if (soonest !== Infinity) {
      ghostTimer = window.setTimeout(scheduleGhostSweep, Math.max(16, soonest - Date.now()));
    }
  }

  function scheduleReconnect(): void {
    if (!live || authRequired.value || reconnectTimer) return;
    const delay = Math.min(15000, 1000 * 2 ** reconnectAttempts);
    reconnectAttempts = Math.min(reconnectAttempts + 1, 5);
    reconnectTimer = window.setTimeout(() => {
      reconnectTimer = 0;
      connectStream();
    }, delay);
  }

  function handleStreamError(): void {
    if (!live || authRequired.value) return;
    if (source && source.readyState === EventSource.CLOSED) {
      source.close();
      source = null;
      scheduleReconnect();
    }
  }

  function connectStream(): void {
    if (!live || authRequired.value || openingStream) return;
    if (source && source.readyState !== EventSource.CLOSED) return;
    if (source) {
      source.close();
      source = null;
    }
    openingStream = true;
    void openProgressStream(enqueueProgress, handleStreamError)
      .then((opened) => {
        openingStream = false;
        if (!live || authRequired.value) {
          opened.close();
          return;
        }
        source = opened;
      })
      .catch(() => {
        openingStream = false;
        scheduleReconnect();
      });
  }

  function beginLive(): void {
    void refresh();
    connectStream();
  }

  function onVisibilityOrFocus(): void {
    if (!live || authRequired.value) return;
    if (document.visibilityState === "visible") {
      reconnectAttempts = 0;
      if (reconnectTimer) {
        window.clearTimeout(reconnectTimer);
        reconnectTimer = 0;
      }
      void refresh();
      connectStream();
    }
  }

  function onOnline(): void {
    if (!live || authRequired.value) return;
    reconnectAttempts = 0;
    if (reconnectTimer) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = 0;
    }
    void refresh();
    connectStream();
  }

  function start(): void {
    if (live) return;
    live = true;
    pollTimer = window.setInterval(() => {
      void refresh();
    }, 4000);
    if (ghosts.size > 0) scheduleGhostSweep();
    document.addEventListener("visibilitychange", onVisibilityOrFocus);
    window.addEventListener("focus", onVisibilityOrFocus);
    window.addEventListener("online", onOnline);
    if (authRequired.value) {
      stopAuthWatch?.();
      stopAuthWatch = watch(authRequired, (blocked) => {
        if (blocked || !live) return;
        stopAuthWatch?.();
        stopAuthWatch = null;
        beginLive();
      });
      return;
    }
    beginLive();
  }

  function stop(): void {
    if (!live) return;
    live = false;
    stopAuthWatch?.();
    stopAuthWatch = null;
    openingStream = false;
    if (reconnectTimer) {
      window.clearTimeout(reconnectTimer);
      reconnectTimer = 0;
    }
    cancelScheduledFlush();
    pendingProgress.clear();
    document.removeEventListener("visibilitychange", onVisibilityOrFocus);
    window.removeEventListener("focus", onVisibilityOrFocus);
    window.removeEventListener("online", onOnline);
    source?.close();
    source = null;
    window.clearInterval(pollTimer);
    pollTimer = 0;
    window.clearTimeout(ghostTimer);
    ghostTimer = 0;
  }

  onMounted(start);
  onActivated(start);
  onDeactivated(stop);
  onUnmounted(stop);

  function setFailedPage(page: number): void {
    failedPage.value = Math.max(1, page);
    void refresh();
  }

  function setOversizedPage(page: number): void {
    oversizedPage.value = Math.max(1, page);
    void refresh();
  }

  function setNodeId(next: string | null): void {
    nodeId.value = next;
    failedPage.value = 1;
    oversizedPage.value = 1;
    initialStatusLoaded = false;
    void refresh();
  }

  return {
    items,
    counts,
    nodeId,
    inFlightCount,
    queueCount,
    successToday,
    successTotal,
    failedPage,
    oversizedPage,
    failedTotal,
    oversizedTotal,
    pageSize,
    setFailedPage,
    setOversizedPage,
    setNodeId,
    refresh,
  };
}
