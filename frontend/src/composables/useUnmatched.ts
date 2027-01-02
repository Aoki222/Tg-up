/**
 * 未命中文件：监控和设置共用一份结果。只有当前可见的页面每 5 秒拉一次。
 */
import { onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from "vue";
import { authRequired, fetchUnmatched } from "../api";
import type { UnmatchedFile } from "../types";

const files = ref<UnmatchedFile[]>([]);
let timer = 0;
let inflight = false;
let activeCount = 0;
let stopAuthWatch: (() => void) | null = null;

async function refresh(): Promise<void> {
  if (authRequired.value) return;
  if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
  if (inflight) return;
  inflight = true;
  try {
    files.value = await fetchUnmatched();
  } catch {
    // 保留上一帧，切回来时不把横幅闪成空。
  } finally {
    inflight = false;
  }
}

function onVisibilityChange(): void {
  if (typeof document !== "undefined" && document.visibilityState === "visible") {
    void refresh();
  }
}

function stopTimer(): void {
  stopAuthWatch?.();
  stopAuthWatch = null;
  if (typeof document !== "undefined") {
    document.removeEventListener("visibilitychange", onVisibilityChange);
  }
  window.clearInterval(timer);
  timer = 0;
}

export function useUnmatchedFiles() {
  return { files };
}

export function useUnmatchedPolling() {
  let running = false;

  function start(): void {
    if (running) return;
    running = true;
    activeCount++;
    if (activeCount === 1) {
      if (typeof document !== "undefined") {
        document.addEventListener("visibilitychange", onVisibilityChange);
      }
      if (authRequired.value) {
        stopAuthWatch?.();
        stopAuthWatch = watch(authRequired, (blocked) => {
          if (blocked) return;
          stopAuthWatch?.();
          stopAuthWatch = null;
          void refresh();
        });
      } else {
        void refresh();
      }
      timer = window.setInterval(() => {
        void refresh();
      }, 5000);
    }
  }

  function stop(): void {
    if (!running) return;
    running = false;
    activeCount--;
    if (activeCount <= 0) {
      activeCount = 0;
      stopTimer();
    }
  }

  onMounted(start);
  onActivated(start);
  onDeactivated(stop);
  onUnmounted(stop);

  return { files };
}
