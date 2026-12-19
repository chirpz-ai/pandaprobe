import axios, {
  type AxiosAdapter,
  type InternalAxiosRequestConfig,
} from "axios";
import { client, configureAuth } from "@/lib/api/client";
import { minerApi } from "@/lib/api/miner";
import { getTrace } from "@/lib/api/traces";
import { getSession } from "@/lib/api/sessions";
import {
  getTraceScoresByTraceId,
  getSessionScoresBySessionId,
} from "@/lib/api/evaluations";
import { queryKeys } from "@/lib/query/keys";

const scope = { org: "a", project: "x" };
const api = minerApi(scope);
const original = client.defaults.adapter;
let current: string;
const token = jest.fn<Promise<string | null>, []>();
const refresh = jest.fn<Promise<string | null>, []>();
const unauthorized = jest.fn();

beforeEach(() => {
  current = scope.project;
  jest.clearAllMocks();
  token.mockResolvedValue("jwt");
  refresh.mockResolvedValue("new");
  configureAuth({
    getToken: token,
    forceRefreshToken: refresh,
    getOrgId: () => scope.org,
    getProjectId: () => current,
    onUnauthorized: unauthorized,
  });
});
afterEach(() => {
  client.defaults.adapter = original;
});

const success = (config: InternalAxiosRequestConfig) => ({
  data: {},
  status: 200,
  statusText: "ok",
  headers: {},
  config,
});

it("scopes queries and management writes to their originating project", async () => {
  const adapter = jest.fn<ReturnType<AxiosAdapter>, Parameters<AxiosAdapter>>(
    async (config) => success(config),
  );
  client.defaults.adapter = adapter;
  await api.command({ action: "pause", expected_version: 4 });
  const [req] = adapter.mock.calls[0];
  expect(req.url).toBe("/v1/miner/pause");
  expect(req.headers.get("X-Organization-ID")).toBe("a");
  expect(req.headers.get("X-Project-ID")).toBe("x");
  expect(req.headers.get("Authorization")).toBe("Bearer jwt");
  expect(req.headers.get("Idempotency-Key")).toMatch(/^[0-9a-f]{32}$/);
  expect(JSON.parse(req.data)).toEqual({ expected_version: 4 });
  expect(queryKeys.miner.view(scope, "node", { id: 2 })).not.toEqual(
    queryKeys.miner.view({ ...scope, project: "y" }, "node", { id: 2 }),
  );
});

it("cancels a pending mutation when the user switches projects during token acquisition", async () => {
  const adapter = jest.fn();
  client.defaults.adapter = adapter;
  token.mockImplementationOnce(async () => {
    current = "other";
    return "jwt";
  });
  await expect(
    api.command({ action: "stop", expected_version: 1 }),
  ).rejects.toMatchObject({ code: "ERR_CANCELED" });
  expect(adapter).not.toHaveBeenCalled();
});

it("drops a response received after switching projects", async () => {
  client.defaults.adapter = async (config) => {
    current = "other";
    return success(config);
  };
  await expect(api.node({ kind: "trace" }, 1)).rejects.toMatchObject({
    code: "ERR_CANCELED",
  });
});

it("does not replay after a scope change during forced token refresh", async () => {
  const adapter = jest.fn<ReturnType<AxiosAdapter>, Parameters<AxiosAdapter>>(
    async (config) => {
      throw new axios.AxiosError(
        "Expired",
        "401",
        config,
        {},
        { ...success(config), status: 401 },
      );
    },
  );
  client.defaults.adapter = adapter;
  refresh.mockImplementationOnce(async () => {
    current = "new";
    return "new";
  });
  await expect(
    api.command({ action: "start", expected_version: 1 }),
  ).rejects.toMatchObject({ code: "ERR_CANCELED" });
  expect(adapter).toHaveBeenCalledTimes(1);
  expect(unauthorized).not.toHaveBeenCalled();
});

it("isolates linked trace, session and score data when target IDs repeat", () => {
  for (const keys of [queryKeys.sessions, queryKeys.traces]) {
    expect(keys.detail("proj-a", "same")).not.toEqual(
      keys.detail("proj-b", "same"),
    );
    expect(keys.scores("proj-a", "same")).not.toEqual(
      keys.scores("proj-b", "same"),
    );
    expect(keys.scores("proj-a", "same")).toEqual([
      ...keys.detail("proj-a", "same"),
      "scores",
    ]);
  }
});

it("cancels linked evidence requests when a token resolves for a different project", async () => {
  const adapter = jest.fn<ReturnType<AxiosAdapter>, Parameters<AxiosAdapter>>(
    async (config) => success(config),
  );
  client.defaults.adapter = adapter;
  const request = { expectedScope: scope };
  token.mockImplementation(async () => {
    current = "another";
    return "jwt";
  });
  const results = await Promise.allSettled([
    getTrace("same", request),
    getSession("same", { limit: 10 }, request),
    getTraceScoresByTraceId("same", request),
    getSessionScoresBySessionId("same", request),
  ]);
  expect(
    results.every((r) => r.status === "rejected" && axios.isCancel(r.reason)),
  ).toBe(true);
  expect(adapter).not.toHaveBeenCalled();
});
