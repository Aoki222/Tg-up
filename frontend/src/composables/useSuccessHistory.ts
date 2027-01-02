/**
 * 传输历史弹层：今天 / 累计口径、分页和服务端全文模糊检索。
 * 翻页时用 keepPreviousData 留着上一页，避免列表先被清空成「正在读取」。
 */
import { computed, onUnmounted, ref, watch, type Ref } from "vue";
import { keepPreviousData, useQuery } from "@tanstack/vue-query";
import { fetchSuccessPage } from "../api";

const SUCCESS_SCOPE_KEY = "uploader.success-scope";

export function useSuccessHistory(
  successToday: Ref<number>,
  successTotal?: Ref<number>,
  nodeId?: Ref<string | null>,
) {
  const successScope = ref<"today" | "all">(loadSuccessScope());
  const successCount = computed(() => successToday.value);
  const successAllFallback = ref(0);
  const successAllTotal = computed(() =>
    successTotal ? successTotal.value : successAllFallback.value,
  );
  const successOpen = ref(false);
  const successPage = ref(1);
  const successPageSize = 50;
  const successSearchText = ref("");
  const debouncedQuery = ref("");
  let searchTimer = 0;

  watch(successSearchText, (value) => {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => {
      debouncedQuery.value = value.trim();
      successPage.value = 1;
    }, 250);
  });

  onUnmounted(() => {
    window.clearTimeout(searchTimer);
  });

  const historyQuery = useQuery({
    queryKey: computed(
      () =>
        [
          "success-history",
          successScope.value,
          successPage.value,
          nodeId?.value ?? null,
          debouncedQuery.value,
        ] as const,
    ),
    queryFn: () =>
      fetchSuccessPage(
        successScope.value,
        successPage.value,
        successPageSize,
        nodeId?.value ?? null,
        debouncedQuery.value || undefined,
      ),
    placeholderData: keepPreviousData,
    enabled: computed(() => successOpen.value),
    staleTime: 0,
  });

  const successItems = computed(() => historyQuery.data.value?.items ?? []);
  const successTotalRows = computed(() => historyQuery.data.value?.total ?? 0);
  const successLoading = computed(() => historyQuery.isFetching.value);
  const successPlaceholder = computed(() => historyQuery.isPlaceholderData.value);
  const successPages = computed(() =>
    Math.max(1, Math.ceil(successTotalRows.value / successPageSize)),
  );

  // 服务端已按 q 检索全库；此处在防抖间隙即时过滤当前页以保持输入顺滑
  const filteredSuccessItems = computed(() => {
    const query = successSearchText.value.trim().toLowerCase();
    if (!query || query === debouncedQuery.value.toLowerCase()) return successItems.value;
    return successItems.value.filter(
      (item) =>
        item.file_name.toLowerCase().includes(query) ||
        (item.folder_name && item.folder_name.toLowerCase().includes(query)),
    );
  });

  function loadSuccessScope(): "today" | "all" {
    return localStorage.getItem(SUCCESS_SCOPE_KEY) === "all" ? "all" : "today";
  }

  function onSuccessScopeChange(value: "today" | "all"): void {
    successScope.value = value;
    localStorage.setItem(SUCCESS_SCOPE_KEY, value);
    if (successOpen.value) {
      successPage.value = 1;
    }
  }

  function toggleSuccessScope(event?: Event): void {
    if (event) event.stopPropagation();
    const next = successScope.value === "today" ? "all" : "today";
    onSuccessScopeChange(next);
  }

  function openSuccess(): void {
    successOpen.value = true;
    successPage.value = 1;
  }

  function closeSuccess(): void {
    successOpen.value = false;
    successSearchText.value = "";
    debouncedQuery.value = "";
  }

  async function shiftSuccessPage(step: number): Promise<void> {
    const next = successPage.value + step;
    if (next < 1 || next > successPages.value) return;
    successPage.value = next;
  }

  watch(historyQuery.data, (data) => {
    if (!data || historyQuery.isPlaceholderData.value) return;
    if (data.page !== successPage.value) successPage.value = data.page;
    if (successScope.value === "all" && !debouncedQuery.value) {
      successAllFallback.value = data.total;
    }
  });

  watch(successCount, () => {
    if (successOpen.value && successPage.value === 1) void historyQuery.refetch();
  });

  return {
    successScope,
    successCount,
    successAllTotal,
    successOpen,
    successPage,
    successPages,
    successTotalRows,
    successItems,
    successLoading,
    successPlaceholder,
    successSearchText,
    filteredSuccessItems,
    onSuccessScopeChange,
    toggleSuccessScope,
    openSuccess,
    closeSuccess,
    shiftSuccessPage,
  };
}
