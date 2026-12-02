import { afterEach, expect, test, vi } from "vitest";
import type { AxiosAdapter } from "axios";
import {
  apiClient,
  authRequired,
  clearAuthStatusCache,
  fetchAuthStatus,
  fetchSystemVersion,
  openProgressStream,
} from "../src/api";

vi.mock("element-plus", () => ({
  ElMessage: { error: () => undefined, success: () => undefined },
}));

afterEach(() => {
  authRequired.value = false;
  clearAuthStatusCache();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

test("public endpoints do not clear authRequired, and 401 clears auth status cache", async () => {
  let statusCalls = 0;
  const original = apiClient.defaults.adapter;
  apiClient.defaults.adapter = (async (cfg) => {
    const url = String(cfg.url);
    if (url === "/api/auth/status") {
      statusCalls += 1;
      return {
        data: { owner_exists: true, authenticated: true, username: "admin", must_change_password: false },
        status: 200,
        statusText: "OK",
        headers: {},
        config: cfg,
      };
    }
    if (url === "/api/system/version") {
      return {
        data: {
          current_version: "1.0.0",
          remote_version: null,
          has_update: false,
          channel: "latest",
          status: "latest",
          commit_message: "",
          commit_url: "",
        },
        status: 200,
        statusText: "OK",
        headers: {},
        config: cfg,
      };
    }
    throw {
      isAxiosError: true,
      message: "Request failed",
      response: {
        status: 401,
        data: { detail: "请先登录" },
      },
      config: cfg,
    };
  }) as AxiosAdapter;

  try {
    await fetchAuthStatus();
    await fetchAuthStatus();
    expect(statusCalls).toBe(1);

    authRequired.value = true;
    await fetchSystemVersion();
    expect(authRequired.value).toBe(true);

    await expect(apiClient.get("/api/tasks")).rejects.toMatchObject({ message: "请先登录" });
    expect(authRequired.value).toBe(true);

    // 401 清掉了 _authStatusCache，再次读取必须重新请求后端
    await fetchAuthStatus();
    expect(statusCalls).toBe(2);
  } finally {
    apiClient.defaults.adapter = original;
  }
});

test("422 validation array detail is formatted cleanly", async () => {
  const original = apiClient.defaults.adapter;
  apiClient.defaults.adapter = (async (cfg) => {
    throw {
      isAxiosError: true,
      message: "Request failed with status code 422",
      response: {
        status: 422,
        data: {
          detail: [{ msg: "Field required" }, { msg: "Input should be a valid integer" }],
        },
      },
      config: cfg,
    };
  }) as AxiosAdapter;

  try {
    await expect(apiClient.post("/api/settings", {})).rejects.toMatchObject({
      message: "Field required; Input should be a valid integer",
    });
  } finally {
    apiClient.defaults.adapter = original;
  }
});

test("openProgressStream ignores malformed JSON progress frames", async () => {
  let listener: ((event: Event) => void) | null = null;
  vi.stubGlobal(
    "EventSource",
    class {
      addEventListener(_name: string, cb: (event: Event) => void): void {
        listener = cb;
      }
      onerror: (() => void) | null = null;
      close(): void {}
    },
  );

  const received: unknown[] = [];
  await openProgressStream((p) => received.push(p));
  expect(listener).not.toBeNull();
  expect(() => listener!({ data: "{not-json" } as MessageEvent<string>)).not.toThrow();
  expect(received).toEqual([]);
});
