import { afterEach, expect, test, vi } from "vitest";
import {
  apiClient,
  clearSettingsCache,
  deleteRoute,
  fetchSettings,
  normalizeDuty,
  normalizeSettings,
  openProgressStream,
  toggleGlobalWatch,
  toggleRootPath,
  toggleRoutePath,
} from "../src/api";
import type { UploadConfig } from "../src/types";
import { pausedObserverRoot } from "../src/watchPath";

vi.mock("element-plus", () => ({
  ElMessage: { error: () => undefined, success: () => undefined },
}));

function config(over: Partial<UploadConfig> = {}): UploadConfig {
  return {
    chat_id: -100,
    observer_roots: [],
    page_dir: "page",
    archive_dir: "uploaded",
    preview: "off",
    caption_template: "",
    topic_creation_enabled: true,
    after_success: "keep",
    auto_slice: false,
    concurrency: 1,
    max_retries: 3,
    upload_timeout_seconds: 1200,
    assigned_timeout_seconds: 600,
    stable_timeout_seconds: 1800,
    watch_extensions: [],
    routes: [],
    chats: [],
    drive_folders: [],
    revision: 42,
    schedule_order: "oldest",
    ...over,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("normalizeDuty fills defaults and keeps a saved rotation", () => {
  const defaults = normalizeDuty(undefined);
  expect(defaults.enabled).toBe(false);
  expect(defaults.active_count).toBe(3);
  expect(defaults.shift_seconds).toBe(480);
  expect(defaults.rest_seconds).toBe(480);

  const saved = normalizeDuty({
    enabled: true,
    active_count: 2,
    shift_seconds: 60,
    rest_seconds: 90,
    phase: "active",
    active: ["a", "b"],
    clock_started: true,
    shift_remaining_seconds: 40,
  });
  expect(saved.enabled).toBe(true);
  expect(saved.active_count).toBe(2);
  expect(saved.shift_seconds).toBe(60);
  expect(saved.active).toEqual(["a", "b"]);
  expect(saved.clock_started).toBe(true);
});

test("normalizeSettings keeps revision and only smallest or oldest", () => {
  const kept = normalizeSettings(config());
  expect(kept.revision).toBe(42);
  expect(kept.schedule_order).toBe("oldest");

  const raw = config();
  (raw as { schedule_order: string }).schedule_order = "newest";
  expect(normalizeSettings(raw).schedule_order).toBe("oldest");
  expect(normalizeSettings(config({ revision: undefined, schedule_order: undefined })).schedule_order).toBe(
    "oldest",
  );
  expect(normalizeSettings(config({ schedule_order: "smallest" })).schedule_order).toBe("smallest");
  expect(normalizeSettings(config({ schedule_order: "natural" })).schedule_order).toBe("natural");
  expect(normalizeSettings(config({ schedule_order: "created" })).schedule_order).toBe("created");
});

test("normalizeSettings clamps a route settle delay", () => {
  const route = {
    name: "live",
    path: "/live",
    chat_id: -100,
    topic_enabled: null,
    enabled: true,
    caption_template: null,
    preview: null,
    topic_mode: null,
    topic_id: null,
    settle_delay_seconds: 180.9,
  };
  const kept = normalizeSettings(config({ routes: [route] }));
  expect(kept.routes[0].settle_delay_seconds).toBe(180);

  const missing = normalizeSettings(
    config({ routes: [{ ...route, settle_delay_seconds: undefined }] }),
  );
  expect(missing.routes[0].settle_delay_seconds).toBe(0);

  const negative = normalizeSettings(
    config({ routes: [{ ...route, settle_delay_seconds: -3 }] }),
  );
  expect(negative.routes[0].settle_delay_seconds).toBe(0);
});

test("a new watch path is added paused", () => {
  const root = pausedObserverRoot("D:/incoming");
  expect(root.enabled).toBe(false);
  expect(root.path).toBe("D:/incoming");
});

test("the progress stream uses the session cookie, not a ticket", async () => {
  const urls: string[] = [];
  vi.stubGlobal(
    "EventSource",
    class {
      constructor(url: string) {
        urls.push(url);
      }
      addEventListener(): void {}
      onerror: (() => void) | null = null;
    },
  );

  await openProgressStream(() => undefined);

  expect(urls).toEqual(["/api/progress/stream"]);
});

test("quick toggles and route delete drop the settings cache", async () => {
  let settingsGets = 0;
  const original = apiClient.defaults.adapter;
  apiClient.defaults.adapter = async (cfg) => {
    const url = String(cfg.url);
    const method = String(cfg.method).toLowerCase();
    let data: unknown = { ok: true };
    if (method === "get" && url === "/api/settings") {
      settingsGets += 1;
      data = config();
    } else if (url.includes("/toggle")) {
      data = { watch_enabled: false, observer_roots: [], routes: [], path: "/a", revision: 43 };
    }
    return { data, status: 200, statusText: "OK", headers: {}, config: cfg };
  };
  try {
    clearSettingsCache();
    await fetchSettings();
    await fetchSettings();
    expect(settingsGets).toBe(1);

    const actions: Array<() => Promise<unknown>> = [
      () => toggleGlobalWatch(),
      () => toggleRootPath("/a"),
      () => toggleRoutePath("/a"),
      () => deleteRoute("/a"),
    ];
    for (const action of actions) {
      const before = settingsGets;
      await action();
      await fetchSettings();
      expect(settingsGets).toBe(before + 1);
    }
  } finally {
    apiClient.defaults.adapter = original;
    clearSettingsCache();
  }
});
