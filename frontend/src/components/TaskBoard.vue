<script setup lang="ts">
/**
 * 单栏任务流：全部 / 正在上传 / 过大 / 失败 / 排队。
 * 排队包含封面生成和等待上传。过大、失败才出现批量菜单。
 */
import { computed, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  cancelQueuedTask,
  deleteAllFailedTasks,
  deleteAllOversizedTasks,
  deleteFailedTask,
  deleteSelectedFailedTasks,
  deleteSelectedOversizedTasks,
  continueSliceTask,
  dispatchOversizedBatch,
  dispatchOversizedTask,
  retryAllFailedTasks,
  retryBoardTask,
  sliceOversizedBatch,
  sliceOversizedTask,
} from "../api";
import type { SkippedTask } from "../api";
import type { BoardTask } from "../types";
import TaskCard from "./TaskCard.vue";
import { t } from "../i18n";

const props = withDefaults(
  defineProps<{
    items: BoardTask[];
    failedPage?: number;
    oversizedPage?: number;
    failedTotal?: number;
    oversizedTotal?: number;
    pageSize?: number;
  }>(),
  { failedPage: 1, oversizedPage: 1, pageSize: 50 },
);

const emit = defineEmits<{
  changeFailedPage: [page: number];
  changeOversizedPage: [page: number];
}>();

const retryingId = ref<number | null>(null);
const dispatchingId = ref<number | null>(null);
const slicingId = ref<number | null>(null);
const retryingAll = ref(false);
const clearing = ref(false);
const oversizedActing = ref(false);
const selectedIds = ref<Set<number>>(new Set());
const oversizedIds = ref<Set<number>>(new Set());
type BoardTab = "all" | "uploading" | "oversized" | "failed" | "queue";
const boardTab = ref<BoardTab>("all");

const buckets = computed(() => {
  const preparing: BoardTask[] = [];
  const pending: BoardTask[] = [];
  const uploading: BoardTask[] = [];
  const oversized: BoardTask[] = [];
  const failed: BoardTask[] = [];
  for (const item of props.items) {
    if (item.status === "preparing") preparing.push(item);
    else if (item.status === "pending") pending.push(item);
    else if (item.status === "assigned" || item.status === "uploading") uploading.push(item);
    else if (item.status === "oversized") oversized.push(item);
    else if (item.status === "failed") failed.push(item);
  }
  return { preparing, pending, uploading, oversized, failed };
});

const queueItems = computed(() => [...buckets.value.preparing, ...buckets.value.pending]);
const failedColumnTotal = computed(() => props.failedTotal ?? buckets.value.failed.length);
const oversizedColumnTotal = computed(() => props.oversizedTotal ?? buckets.value.oversized.length);
const activeTotal = computed(
  () =>
    buckets.value.uploading.length +
    oversizedColumnTotal.value +
    failedColumnTotal.value +
    queueItems.value.length,
);
interface SectionMeta {
  key: "uploading" | "oversized" | "failed" | "queue";
  title: string;
  sub: string;
  dotClass: string;
  items: BoardTask[];
}

const allSections = computed<SectionMeta[]>(() => [
  {
    key: "uploading",
    title: t("board.titleUploading"),
    sub: t("board.subUploading"),
    dotClass: "dot-uploading",
    items: buckets.value.uploading,
  },
  {
    key: "oversized",
    title: t("board.titleOversized"),
    sub: t("board.subOversized"),
    dotClass: "dot-oversized",
    items: buckets.value.oversized,
  },
  {
    key: "failed",
    title: t("board.titleFailed"),
    sub: t("board.subFailed"),
    dotClass: "dot-failed",
    items: buckets.value.failed,
  },
  {
    key: "queue",
    title: t("board.titleQueue"),
    sub: t("board.subQueue"),
    dotClass: "dot-queue",
    items: queueItems.value,
  },
]);

function sectionCountLabel(section: SectionMeta): string {
  if (section.key === "uploading") return t("board.countUploading", { n: section.items.length });
  if (section.key === "oversized") return t("board.countOversized", { n: oversizedColumnTotal.value });
  if (section.key === "failed") return t("board.countFailed", { n: failedColumnTotal.value });
  return t("board.countQueue", { n: section.items.length });
}

function pagerFor(key: string): { page: number; pages: number; total: number } | null {
  if (key !== "failed" && key !== "oversized") return null;
  const total = key === "failed" ? failedColumnTotal.value : oversizedColumnTotal.value;
  const size = props.pageSize || 50;
  if (total <= size) return null;
  const page = key === "failed" ? props.failedPage || 1 : props.oversizedPage || 1;
  return { page, pages: Math.max(1, Math.ceil(total / size)), total };
}

function pageAtStart(key: string): boolean {
  return (pagerFor(key)?.page ?? 1) <= 1;
}

function pageAtEnd(key: string): boolean {
  const pager = pagerFor(key);
  return pager == null || pager.page >= pager.pages;
}

function pageLabel(key: string): string {
  const pager = pagerFor(key);
  if (pager == null) return "";
  return t("board.page", { page: pager.page, pages: pager.pages, total: pager.total });
}

function goPage(key: string, delta: number): void {
  if (key !== "failed" && key !== "oversized") return;
  const page = (key === "failed" ? props.failedPage : props.oversizedPage) || 1;
  if (key === "failed") emit("changeFailedPage", page + delta);
  else emit("changeOversizedPage", page + delta);
}

const streamSections = computed(() => {
  if (boardTab.value === "all") {
    return allSections.value.filter((section) => section.items.length > 0);
  }
  return allSections.value.filter((section) => section.key === boardTab.value);
});
async function onRetry(id: number): Promise<void> {
  // 调用后端将单条 failed 任务重新置为 pending。
  if (retryingId.value !== null || retryingAll.value) return;
  retryingId.value = id;
  try {
    const status = await retryBoardTask(id);
    ElMessage.success(status === "oversized" ? t("board.parkedOne") : t("board.requeued"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.retryFailed"));
  } finally {
    retryingId.value = null;
  }
}

async function onRetryAll(): Promise<void> {
  // 批量重试失败任务，并把缺失文件数量反馈给用户。
  if (retryingAll.value || retryingId.value !== null || failedColumnTotal.value === 0) return;
  retryingAll.value = true;
  try {
    const result = await retryAllFailedTasks();
    const notes: string[] = [];
    if (result.retried > 0) notes.push(t("board.requeuedN", { n: result.retried }));
    if (result.parked > 0) notes.push(t("board.parkedN", { n: result.parked }));
    if (result.skipped > 0) notes.push(t("board.skippedN", { n: result.skipped }));
    if (notes.length === 0) {
      ElMessage.info(t("board.nothingToRetry"));
    } else if (result.retried === 0 && result.parked === 0) {
      ElMessage.warning(t("board.missingSkipped", { n: result.skipped }));
    } else {
      ElMessage.success(notes.join(t("common.sentenceSep")));
    }
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.retryAllFailed"));
  } finally {
    retryingAll.value = false;
  }
}

const selectedCount = computed(() => selectedIds.value.size);
const oversizedCount = computed(() => oversizedIds.value.size);
const failedBusy = computed(
  () =>
    retryingAll.value ||
    retryingId.value !== null ||
    clearing.value ||
    dispatchingId.value !== null ||
    slicingId.value !== null ||
    oversizedActing.value,
);

function toggleSelect(id: number): void {
  // 切换失败任务的批量删除选择状态。
  const next = new Set(selectedIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  selectedIds.value = next;
}

function toggleOversized(id: number): void {
  const next = new Set(oversizedIds.value);
  if (next.has(id)) next.delete(id);
  else next.add(id);
  oversizedIds.value = next;
}

function forgetSelected(ids: number[]): void {
  // 删除任务后同步移除本地已选 ID，避免残留选择影响按钮状态。
  const next = new Set(selectedIds.value);
  for (const id of ids) next.delete(id);
  selectedIds.value = next;
  const oversized = new Set(oversizedIds.value);
  for (const id of ids) oversized.delete(id);
  oversizedIds.value = oversized;
}

function reportBatch(doneLabel: string, done: number, skipped: SkippedTask[]): void {
  const head = done > 0 ? t("board.batchHead", { label: doneLabel, n: done }) : "";
  const tail =
    skipped.length > 0
      ? t("board.batchSkip", {
          n: skipped.length,
          detail: skipped
            .slice(0, 3)
            .map((item) => `${item.file_name || t("common.file")} ${item.reason}`)
            .join(t("common.listSep")),
        })
      : "";
  const text = [head, tail].filter(Boolean).join(t("common.sentenceSep"));
  if (!text) {
    ElMessage.info(t("board.nothingToDo"));
    return;
  }
  if (skipped.length > 0) ElMessage.warning(text);
  else ElMessage.success(text);
}

async function onDispatch(id: number): Promise<void> {
  // 过大文件只交给个人号。没有个人号时后端返回「没有可用的个人账号」。
  if (failedBusy.value) return;
  dispatchingId.value = id;
  try {
    await dispatchOversizedTask(id);
    ElMessage.success(t("board.sentUser"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.sendUserFailed"));
  } finally {
    dispatchingId.value = null;
  }
}

async function onSlice(id: number): Promise<void> {
  if (failedBusy.value) return;
  const task = props.items.find((item) => item.id === id);
  const min = task?.slice_min_parts && task.slice_min_parts > 1 ? task.slice_min_parts : 2;
  let parts = min;
  try {
    const result = await ElMessageBox.prompt(
      t("board.slicePrompt", { min }),
      t("board.sliceTitle"),
      {
        inputValue: String(min),
        inputPattern: /^[1-9]\d*$/,
        inputErrorMessage: t("board.sliceCount"),
        confirmButtonText: t("board.startSlice"),
        cancelButtonText: t("common.cancel"),
      },
    );
    parts = Number(result.value);
  } catch {
    return;
  }
  if (parts < min || parts > 30) {
    ElMessage.error(t("board.sliceRange", { min }));
    return;
  }
  slicingId.value = id;
  try {
    await sliceOversizedTask(id, parts);
    ElMessage.success(t("board.sliced"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.sliceFailed"));
  } finally {
    slicingId.value = null;
  }
}

async function onCancel(id: number): Promise<void> {
  if (failedBusy.value) return;
  clearing.value = true;
  try {
    await cancelQueuedTask(id);
    ElMessage.success(t("card.cancelled"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("card.cancelFailed"));
  } finally {
    clearing.value = false;
  }
}

async function onContinueSlice(id: number): Promise<void> {
  if (failedBusy.value) return;
  slicingId.value = id;
  try {
    await continueSliceTask(id);
    ElMessage.success(t("board.continued"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.continueFailed"));
  } finally {
    slicingId.value = null;
  }
}

async function onRemove(id: number): Promise<void> {
  // 删除单条失败记录；只删除数据库记录，不触碰本地文件。
  if (failedBusy.value) return;
  clearing.value = true;
  try {
    await deleteFailedTask(id);
    forgetSelected([id]);
    ElMessage.success(t("board.cleared"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.clearFailed"));
  } finally {
    clearing.value = false;
  }
}

async function onRemoveSelected(): Promise<void> {
  // 将选中的失败任务 ID 一次提交给后端删除。
  const ids = [...selectedIds.value];
  if (failedBusy.value || ids.length === 0) return;
  clearing.value = true;
  try {
    const deleted = await deleteSelectedFailedTasks(ids);
    selectedIds.value = new Set();
    ElMessage.success(deleted ? t("board.clearedN", { n: deleted }) : t("board.nothingToClear"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.clearFailed"));
  } finally {
    clearing.value = false;
  }
}

async function onRemoveAll(): Promise<void> {
  // 二次确认后删除全部失败记录，并保留磁盘文件。
  if (failedBusy.value || failedColumnTotal.value === 0) return;
  try {
    await ElMessageBox.confirm(t("board.clearAllFailedBody"), t("board.clearAll"), {
      type: "warning",
      confirmButtonText: t("common.clear"),
      cancelButtonText: t("common.cancel"),
      confirmButtonClass: "el-button--danger",
    });
  } catch {
    return;
  }
  clearing.value = true;
  try {
    const deleted = await deleteAllFailedTasks();
    selectedIds.value = new Set();
    ElMessage.success(deleted ? t("board.clearedN", { n: deleted }) : t("board.nothingToClear"));
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.clearFailed"));
  } finally {
    clearing.value = false;
  }
}

async function onSliceBatch(ids: number[]): Promise<void> {
  if (failedBusy.value) return;
  if (ids.length === 0) {
    try {
      await ElMessageBox.confirm(
        `确定对全部 ${oversizedColumnTotal.value} 个过大视频开始批量切片？这会占用较高磁盘与 CPU。`,
        t("board.sliceAll"),
        {
          type: "warning",
          confirmButtonText: t("board.startSlice"),
          cancelButtonText: t("common.cancel"),
        },
      );
    } catch {
      return;
    }
  }
  oversizedActing.value = true;
  try {
    const result = await sliceOversizedBatch(ids);
    reportBatch(t("board.slicedLabel"), result.queued, result.skipped);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.sliceFailed"));
  } finally {
    oversizedActing.value = false;
  }
}

async function onDispatchBatch(ids: number[]): Promise<void> {
  if (failedBusy.value) return;
  if (ids.length === 0) {
    try {
      await ElMessageBox.confirm(
        `确定将全部 ${oversizedColumnTotal.value} 个过大文件交由个人号上传？`,
        t("board.sendAllUser"),
        {
          type: "warning",
          confirmButtonText: t("common.ok"),
          cancelButtonText: t("common.cancel"),
        },
      );
    } catch {
      return;
    }
  }
  oversizedActing.value = true;
  try {
    const result = await dispatchOversizedBatch(ids);
    reportBatch(t("board.sentLabel"), result.assigned, result.skipped);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.sendUserFailed"));
  } finally {
    oversizedActing.value = false;
  }
}

async function onRemoveOversizedSelected(): Promise<void> {
  const ids = [...oversizedIds.value];
  if (failedBusy.value || ids.length === 0) return;
  try {
    await ElMessageBox.confirm(
      `确定清除选中的 ${ids.length} 条过大任务记录？（不会删除磁盘文件）`,
      t("board.clearSelected", { n: ids.length }),
      {
        type: "warning",
        confirmButtonText: t("common.clear"),
        cancelButtonText: t("common.cancel"),
        confirmButtonClass: "el-button--danger",
      },
    );
  } catch {
    return;
  }
  oversizedActing.value = true;
  try {
    const result = await deleteSelectedOversizedTasks(ids);
    oversizedIds.value = new Set();
    reportBatch(t("board.clearedLabel"), result.deleted, result.skipped);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.clearFailed"));
  } finally {
    oversizedActing.value = false;
  }
}

async function onRemoveOversizedAll(): Promise<void> {
  if (failedBusy.value || oversizedColumnTotal.value === 0) return;
  try {
    await ElMessageBox.confirm(t("board.clearAllOversizedBody"), t("board.clearAll"), {
      type: "warning",
      confirmButtonText: t("common.clear"),
      cancelButtonText: t("common.cancel"),
      confirmButtonClass: "el-button--danger",
    });
  } catch {
    return;
  }
  oversizedActing.value = true;
  try {
    const result = await deleteAllOversizedTasks();
    oversizedIds.value = new Set();
    reportBatch(t("board.clearedLabel"), result.deleted, result.skipped);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : t("board.clearFailed"));
  } finally {
    oversizedActing.value = false;
  }
}


</script>

<template>
  <section class="stream" :aria-label="t('board.aria')">
    <!-- 看板选项卡分类控制器与动作条 -->
    <div class="stream-tabs">
      <div class="tabs-group">
        <button
          type="button"
          class="tab-btn"
          :class="{ on: boardTab === 'all' }"
          @click="boardTab = 'all'"
        >
          <span>{{ t("board.tabAll") }}</span>
          <span class="tab-badge badge-all">{{ activeTotal }}</span>
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ on: boardTab === 'uploading' }"
          @click="boardTab = 'uploading'"
        >
          <span class="status-dot dot-uploading"></span>
          <span>{{ t("board.tabUploading") }}</span>
          <span class="tab-badge badge-uploading">{{ buckets.uploading.length }}</span>
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ on: boardTab === 'oversized' }"
          @click="boardTab = 'oversized'"
        >
          <span class="status-dot dot-oversized"></span>
          <span>{{ t("board.tabOversized") }}</span>
          <span class="tab-badge badge-oversized">{{ oversizedColumnTotal }}</span>
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ on: boardTab === 'failed' }"
          @click="boardTab = 'failed'"
        >
          <span class="status-dot dot-failed"></span>
          <span>{{ t("board.tabFailed") }}</span>
          <span class="tab-badge badge-failed">{{ failedColumnTotal }}</span>
        </button>
        <button
          type="button"
          class="tab-btn"
          :class="{ on: boardTab === 'queue' }"
          @click="boardTab = 'queue'"
        >
          <span class="status-dot dot-queue"></span>
          <span>{{ t("board.tabQueue") }}</span>
          <span class="tab-badge badge-queue">{{ queueItems.length }}</span>
        </button>
      </div>

      <!-- 右侧动作区与状态统计 -->
      <div class="tabs-actions">
        <!-- 全部看板模式：显示任务总数概览 -->
        <span v-if="boardTab === 'all'" class="summary-text font-mono">
          {{ t("board.summaryAll", { n: activeTotal }) }}
        </span>

        <!-- 正在上传或排队模式：显示简要状态 -->
        <span v-else-if="boardTab === 'uploading'" class="summary-text font-mono">
          {{ t("board.summaryUploading", { n: buckets.uploading.length }) }}
        </span>
        <span v-else-if="boardTab === 'queue'" class="summary-text font-mono">
          {{ t("board.summaryQueue", { n: queueItems.length }) }}
        </span>

        <!-- 过大看板模式：批量操作按钮群 -->
        <div v-else-if="boardTab === 'oversized'" class="action-btn-group">
          <button
            v-if="oversizedCount > 0"
            type="button"
            class="action-btn accent"
            :disabled="failedBusy"
            @click="onSliceBatch([...oversizedIds])"
          >
            {{ t("board.sliceSelected", { n: oversizedCount }) }}
          </button>
          <button
            type="button"
            class="action-btn"
            :disabled="failedBusy || oversizedColumnTotal === 0"
            @click="onSliceBatch([])"
          >
            {{ t("board.sliceAll") }}
          </button>
          <button
            type="button"
            class="action-btn"
            :disabled="failedBusy || oversizedColumnTotal === 0"
            @click="onDispatchBatch([])"
          >
            {{ t("board.sendAllUser") }}
          </button>
          <button
            v-if="oversizedCount > 0"
            type="button"
            class="action-btn danger-text"
            :disabled="failedBusy"
            @click="onRemoveOversizedSelected"
          >
            {{ t("board.clearSelected", { n: oversizedCount }) }}
          </button>
          <button
            type="button"
            class="action-btn danger"
            :disabled="failedBusy || oversizedColumnTotal === 0"
            @click="onRemoveOversizedAll"
          >
            {{ t("board.clearAll") }}
          </button>
        </div>

        <!-- 失败看板模式：重试与清除按钮群 -->
        <div v-else-if="boardTab === 'failed'" class="action-btn-group">
          <button
            type="button"
            class="action-btn danger-bg"
            :disabled="failedBusy || failedColumnTotal === 0"
            @click="onRetryAll"
          >
            {{ retryingAll ? t("board.retrying") : t("board.retryAll") }}
          </button>
          <button
            v-if="selectedCount > 0"
            type="button"
            class="action-btn danger-text"
            :disabled="failedBusy"
            @click="onRemoveSelected"
          >
            {{ t("board.clearSelected", { n: selectedCount }) }}
          </button>
          <button
            type="button"
            class="action-btn danger"
            :disabled="failedBusy || failedColumnTotal === 0"
            @click="onRemoveAll"
          >
            {{ t("board.clearAll") }}
          </button>
        </div>
      </div>
    </div>

    <!-- 局部滑动任务卡片流 -->
    <div class="stream-scroll">
      <section
        v-for="section in streamSections"
        :key="section.key"
        class="stream-section"
      >
        <!-- 分组标题条 (在全部看板模式下展示完整分类头，以及单项分组快捷按钮) -->
        <div v-if="boardTab === 'all'" class="section-header">
          <div class="section-header-left">
            <span class="status-dot" :class="section.dotClass"></span>
            <span class="section-title">{{ section.title }}</span>
            <span class="section-sub" :class="section.key">· {{ section.sub }}</span>
          </div>

          <div class="section-header-right">
            <span class="section-count-badge font-mono" :class="section.key">
              {{ sectionCountLabel(section) }}
            </span>

            <!-- 在全部看板视图下，也直接支持过大和失败的直接快捷操作 -->
            <template v-if="section.key === 'oversized' && section.items.length > 0">
              <button
                type="button"
                class="mini-action-btn"
                :disabled="failedBusy"
                @click="onSliceBatch([])"
              >
                {{ t("board.sliceAll") }}
              </button>
              <button
                type="button"
                class="mini-action-btn danger"
                :disabled="failedBusy"
                @click="onRemoveOversizedAll"
              >
                {{ t("board.clearAll") }}
              </button>
            </template>

            <template v-else-if="section.key === 'failed' && section.items.length > 0">
              <button
                type="button"
                class="mini-action-btn accent"
                :disabled="failedBusy"
                @click="onRetryAll"
              >
                {{ retryingAll ? t("board.retrying") : t("board.retryAll") }}
              </button>
              <button
                type="button"
                class="mini-action-btn danger"
                :disabled="failedBusy"
                @click="onRemoveAll"
              >
                {{ t("board.clearAll") }}
              </button>
            </template>
          </div>
        </div>

        <!-- 任务卡片列表 -->
        <div class="section-cards">
          <TaskCard
            v-for="task in section.items"
            :key="task.id"
            :task="task"
            :busy="failedBusy"
            :retrying="retryingAll || retryingId === task.id"
            :dispatching="dispatchingId === task.id"
            :selectable="boardTab === section.key && (section.key === 'failed' || section.key === 'oversized')"
            :selected="section.key === 'oversized' ? oversizedIds.has(task.id) : selectedIds.has(task.id)"
            @retry="onRetry"
            @remove="onRemove"
            @cancel="onCancel"
            @toggle="section.key === 'oversized' ? toggleOversized($event) : toggleSelect($event)"
            @dispatch="onDispatch"
            @slice="onSlice"
            @continue="onContinueSlice"
          />
        </div>

        <div v-if="pagerFor(section.key)" class="section-pager">
          <button type="button" :disabled="pageAtStart(section.key)" @click="goPage(section.key, -1)">
            {{ t("board.prev") }}
          </button>
          <span class="font-mono">{{ pageLabel(section.key) }}</span>
          <button type="button" :disabled="pageAtEnd(section.key)" @click="goPage(section.key, 1)">
            {{ t("board.next") }}
          </button>
        </div>

        <!-- 列表空状态 (当特定分类无任务时) -->
        <div v-if="section.items.length === 0" class="empty-state-card">
          <span class="empty-dot"></span>
          <span>{{ t("board.emptyCategory") }}</span>
        </div>
      </section>

      <!-- 全局没有任何任务时的优雅空状态 -->
      <div v-if="streamSections.length === 0" class="empty-board-wrap">
        <div class="empty-board-inner">
          <div class="empty-icon-ring">
            <svg class="empty-svg" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z" />
            </svg>
          </div>
          <p class="empty-title">{{ t("board.emptyTitle") }}</p>
          <p class="empty-desc">{{ t("board.emptyDesc") }}</p>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.stream {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  height: 100%;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg, 14px);
  box-shadow: var(--shadow);
  overflow: hidden;
}

.stream-tabs {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border-light, rgba(0, 0, 0, 0.06));
  flex-shrink: 0;
}

.tabs-group {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 3px;
  background: #f1f3f1;
  border-radius: var(--radius-md, 10px);
}

.tab-btn {
  border: 0;
  background: transparent;
  border-radius: var(--radius-sm, 6px);
  padding: 6px 12px;
  font-size: 13px;
  color: var(--text-secondary);
  cursor: pointer;
  display: flex;
  align-items: center;
  gap: 5px;
  font-weight: 500;
  transition: all 0.15s ease;
}

.tab-btn:hover {
  color: var(--text);
}

.tab-btn.on {
  background: #ffffff;
  color: var(--text);
  font-weight: 700;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}

.status-dot {
  width: 7px;
  height: 7px;
  border-radius: var(--radius-full, 9999px);
  flex-shrink: 0;
}

.dot-uploading {
  background: var(--accent, #28995a);
}

.dot-oversized {
  background: #f59e0b;
}

.dot-failed {
  background: #ef4444;
}

.dot-queue {
  background: #9ca3af;
}

.tab-badge {
  padding: 1.5px 7px;
  border-radius: var(--radius-full, 9999px);
  font-size: 11.5px;
  font-weight: 700;
  font-family: ui-monospace, monospace;
}

.badge-all {
  background: #1f2937;
  color: #ffffff;
}

.badge-uploading {
  background: rgba(40, 153, 90, 0.12);
  color: #28995a;
}

.badge-oversized {
  background: #fef3c7;
  color: #b45309;
}

.badge-failed {
  background: #fee2e2;
  color: #b91c1c;
}

.badge-queue {
  background: #e5e7eb;
  color: #4b5563;
}

.tabs-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
  margin-left: auto;
}

.summary-text {
  font-size: 12.5px;
  color: var(--text-secondary);
  font-family: ui-monospace, monospace;
}

.action-btn-group {
  display: flex;
  align-items: center;
  gap: 6px;
}

.action-btn {
  padding: 5px 12px;
  border-radius: var(--radius-sm, 6px);
  border: 1px solid var(--border, rgba(0, 0, 0, 0.1));
  background: #ffffff;
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
  color: var(--text);
}

.action-btn:hover:not(:disabled) {
  background: #f9fafb;
}

.action-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.action-btn.accent {
  background: var(--accent, #28995a);
  color: #ffffff;
  border-color: var(--accent, #28995a);
}

.action-btn.accent:hover:not(:disabled) {
  background: #22834d;
}

.action-btn.danger-bg {
  background: #dc2626;
  color: #ffffff;
  border-color: #dc2626;
}

.action-btn.danger-bg:hover:not(:disabled) {
  background: #b91c1c;
}

.action-btn.danger {
  border-color: #fecaca;
  color: #dc2626;
  background: #ffffff;
}

.action-btn.danger:hover:not(:disabled) {
  background: #fef2f2;
}

.action-btn.danger-text {
  color: #dc2626;
  border-color: var(--border, rgba(0, 0, 0, 0.1));
}

.stream-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.stream-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding-bottom: 4px;
  font-size: 13px;
  border-bottom: 1px solid rgba(0, 0, 0, 0.04);
}

.section-header-left {
  display: flex;
  align-items: center;
  gap: 6px;
}

.section-title {
  font-weight: 700;
  color: var(--text);
  font-size: 14px;
}

.section-sub {
  font-weight: 400;
  color: var(--text-secondary);
  font-size: 12px;
}

.section-sub.oversized {
  color: #92400e;
}

.section-sub.failed {
  color: #b91c1c;
}

.section-header-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.section-count-badge {
  font-size: 12px;
  color: var(--text-secondary);
  font-weight: 500;
}

.section-count-badge.uploading {
  color: #28995a;
  font-weight: 600;
}

.section-count-badge.oversized {
  color: #92400e;
  font-weight: 600;
}

.section-count-badge.failed {
  color: #b91c1c;
  font-weight: 600;
}

.section-count-badge.queue {
  color: #6b7280;
}

.mini-action-btn {
  padding: 3px 9px;
  border-radius: var(--radius-sm, 6px);
  border: 1px solid var(--border, rgba(0, 0, 0, 0.1));
  background: #ffffff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.12s ease;
}

.mini-action-btn:hover:not(:disabled) {
  background: #f3f4f6;
}

.mini-action-btn.accent {
  background: var(--accent, #28995a);
  color: #ffffff;
  border-color: var(--accent, #28995a);
}

.mini-action-btn.danger {
  border-color: #fca5a5;
  color: #dc2626;
  background: #ffffff;
}

.mini-action-btn.danger:hover:not(:disabled) {
  background: #fef2f2;
}

.section-cards {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.section-pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 2px 0 6px;
  font-size: 12px;
  color: var(--text-secondary);
}

.section-pager button {
  border: 1px solid var(--border, rgba(0, 0, 0, 0.12));
  background: #fff;
  border-radius: 6px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
}

.section-pager button:disabled {
  opacity: 0.45;
  cursor: default;
}

.empty-state-card {
  padding: 18px;
  border-radius: var(--radius-md, 10px);
  border: 1px dashed var(--border, rgba(0, 0, 0, 0.1));
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  font-size: 13px;
  color: var(--text-secondary);
  background: #fafbfa;
}

.empty-dot {
  width: 5px;
  height: 5px;
  border-radius: var(--radius-full, 9999px);
  background: #9ca3af;
}

.empty-board-wrap {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 48px 16px;
}

.empty-board-inner {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
}

.empty-icon-ring {
  width: 44px;
  height: 44px;
  border-radius: var(--radius-full, 9999px);
  background: #f3f5f3;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 12px;
}

.empty-svg {
  width: 22px;
  height: 22px;
  color: var(--accent, #28995a);
}

.empty-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--text);
  margin: 0 0 4px;
}

.empty-desc {
  font-size: 12.5px;
  color: var(--text-secondary);
  margin: 0;
}

@media (max-width: 860px) {
  .stream {
    height: 100%;
    min-width: 0;
    max-width: 100%;
    min-height: 0;
    overflow: hidden;
    border-radius: 0;
    border-left: 0;
    border-right: 0;
    box-shadow: none;
  }

  .stream-tabs {
    display: contents;
  }

  .tabs-group {
    order: 0;
    display: flex;
    flex-shrink: 0;
    flex-wrap: nowrap;
    align-items: center;
    gap: 6px;
    align-self: stretch;
    width: auto;
    min-width: 0;
    max-width: calc(100% - 24px);
    margin: 8px 12px 0;
    padding: 4px;
    overflow-x: auto;
    scrollbar-width: none;
    -webkit-overflow-scrolling: touch;
  }

  .tabs-group::-webkit-scrollbar {
    display: none;
  }

  .tab-btn {
    flex: 0 0 auto;
    min-height: 40px;
    white-space: nowrap;
  }

  .stream-scroll {
    order: 1;
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior: contain;
    padding: 12px;
  }

  .tabs-actions {
    order: 2;
    flex-shrink: 0;
    width: 100%;
    min-width: 0;
    max-width: 100%;
    margin: 0;
    padding: 8px 12px;
    border-top: 1px solid var(--border-light, rgba(0, 0, 0, 0.06));
    background: var(--surface, #ffffff);
  }

  .summary-text {
    display: none;
  }

  .tabs-actions:not(:has(.action-btn-group)) {
    display: none;
  }

  .action-btn-group {
    width: 100%;
    min-width: 0;
    max-width: 100%;
    flex-wrap: nowrap;
    gap: 8px;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    scrollbar-width: none;
  }

  .action-btn {
    flex: 0 0 auto;
    min-height: 44px;
    padding: 8px 14px;
    font-size: 14px;
    white-space: nowrap;
  }

  .section-header {
    align-items: flex-start;
    flex-wrap: wrap;
    gap: 8px;
  }

  .section-header-right {
    width: 100%;
    justify-content: flex-start;
    flex-wrap: nowrap;
    gap: 8px;
    overflow-x: auto;
  }

  .mini-action-btn {
    flex: 0 0 auto;
    min-height: 40px;
    padding: 6px 12px;
    font-size: 13px;
  }
}
</style>
