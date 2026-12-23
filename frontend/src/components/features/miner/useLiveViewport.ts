/** Recover a visible snapshot without retry loops on fast-moving projects. */
import { useEffect } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import {
  httpCode,
  type Bounds,
  type Filter,
  type Overview,
  type InboxLane,
  type MinerApi,
  type View,
  type ViewportData,
  type ViewportRequest,
} from "@/lib/api/miner";
import { queryKeys } from "@/lib/query/keys";
import { decodeTile } from "./geometry";
import { since, type Range } from "./windows";

export function tileQuery(api: MinerApi, view: View, tile: string) {
  return {
    queryKey: queryKeys.miner.view(api.scope, "map", { ...view, tile }),
    queryFn: async ({ signal }: { signal: AbortSignal }) =>
      decodeTile(await api.tile(view, tile, signal), view.snapshot, tile),
    retry: false,
    staleTime: Infinity,
    gcTime: 25000,
  };
}

type Resource = {
  snapshot?: string;
  lane?: InboxLane;
  tile?: string;
  linkBounds?: Bounds;
  focus?: number;
  id?: string | number;
};

function visible(
  qc: QueryClient,
  api: MinerApi,
  view: View,
  expiredOnly = true,
) {
  const request: ViewportRequest = { tiles: [] };
  let expired = false;
  const roots = queryKeys.miner.all(api.scope.org, api.scope.project);
  const queries = qc
    .getQueryCache()
    .findAll({ type: "active", queryKey: roots });
  for (const q of queries) {
    const [, , , resource, props] = q.queryKey;
    const options = props as Resource | undefined;
    if (options?.snapshot !== view.snapshot) continue;
    switch (resource) {
      case "map":
        if (options.tile) request.tiles.push(options.tile);
        break;
      case "links":
      case "path":
        request.bounds = options.linkBounds;
        if (options.focus) request.focus = options.focus;
        break;
      case "nodes":
        request.nodes = true;
        break;
      case "conversation":
        if (typeof options.id === "number") request.conversation = options.id;
        break;
      case "members":
      case "issue":
        if (typeof options.id === "string") request.issue = options.id;
        break;
      case "issues":
        if (options.lane) request.lane = options.lane;
        break;
      default:
        continue;
    }
    if (httpCode(q.state.error) === 409) expired = true;
  }
  return !expiredOnly || expired ? request : undefined;
}

export function installViewport(
  qc: QueryClient,
  api: MinerApi,
  previous: View,
  request: ViewportRequest,
  frame: ViewportData,
  next?: Filter,
) {
  const { snapshot: previousSnapshot, ...before } = previous;
  const filter = next ?? before;
  const { overview, issues, tiles, nodes, links, path, detail, members } =
    frame;
  const view = { ...filter, snapshot: overview.snapshot };
  const key = (name: string, extra?: object) =>
    queryKeys.miner.view(api.scope, name, { ...view, ...extra });
  const overviewKey = queryKeys.miner.view(api.scope, "overview", filter);
  if (
    qc.getQueryData<Overview>(
      queryKeys.miner.view(api.scope, "overview", before),
    )?.snapshot !== previousSnapshot
  )
    return;
  if (
    [issues, links, path, nodes, detail, members, frame.conversation].some(
      (v) => v && v.snapshot !== view.snapshot,
    )
  )
    throw new Error("Incomplete Miner refresh.");
  // Decode the entire visible set first. An invalid tile must never partially
  // advance a visible frame. All the ordinary cache keys remain project scoped.
  const buffers = request.tiles.map((tile) => {
    const binary = atob(tiles[tile]);
    const buffer = Uint8Array.from(binary, (c) => c.charCodeAt(0)).buffer;
    return { tile, data: decodeTile(buffer, view.snapshot, tile) };
  });
  const first = (value: unknown) => ({
    pages: [value],
    pageParams: [undefined],
  });
  qc.setQueryData(key("issues", { lane: request.lane }), first(issues));
  if (nodes) qc.setQueryData(key("nodes"), first(nodes));
  if (links)
    qc.setQueryData(key("links", { linkBounds: request.bounds }), links);
  if (path)
    qc.setQueryData(
      key("path", { linkBounds: request.bounds, focus: request.focus }),
      path,
    );
  if (frame.conversation)
    qc.setQueryData(
      key("conversation", { id: request.conversation }),
      frame.conversation,
    );
  if (detail) qc.setQueryData(key("issue", { id: request.issue }), detail);
  if (members)
    qc.setQueryData(key("members", { id: request.issue }), first(members));
  for (const { tile, data } of buffers)
    qc.setQueryData(key("map", { tile }), data);
  qc.setQueryData(overviewKey, overview);
}

export function useLiveViewport(api: MinerApi, view: View) {
  const qc = useQueryClient();
  const identity = JSON.stringify(view);
  useEffect(() => {
    const previous: View = JSON.parse(identity);
    if (!previous.snapshot) return;
    const { snapshot, ...filter } = previous;
    const controller = new AbortController();
    let pending = false;
    let timer: number | undefined;
    // Query completions may arrive in any order. Group 409s for this one
    // mounted snapshot and collect the active viewport after the render.
    function schedule() {
      if (pending || timer !== undefined) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        const request = visible(qc, api, previous);
        if (!request || request.tiles.length > 12) return;
        pending = true;
        api
          .viewport(filter, request, controller.signal)
          .then((frame) => {
            if (
              !controller.signal.aborted &&
              frame.overview.snapshot !== snapshot
            )
              installViewport(qc, api, previous, request, frame);
          })
          .catch(() => {
            // The original query's explicit refresh action stays available.
            // Never retry a rejected or failed frame in a tight loop.
          });
      }, 70);
    }
    const unsubscribe = qc.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && httpCode(event.query.state.error) === 409)
        schedule();
    });
    schedule();
    return () => {
      unsubscribe();
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [api, identity, qc]);
}

/** Fetch the next visible frame while the current canvas is still usable. */
export function usePublication(
  api: MinerApi,
  filter: Filter,
  current: Overview | undefined,
  changed: number | undefined,
  warm: boolean,
) {
  const qc = useQueryClient();
  const identity = JSON.stringify(filter);
  useEffect(() => {
    if (!current || changed === undefined || current.watermark >= changed)
      return;
    for (const resource of ["usage", "status"]) {
      void qc.invalidateQueries({
        queryKey: queryKeys.miner.view(api.scope, resource),
      });
    }
    const cohort: Filter = JSON.parse(identity);
    const previous = { ...cohort, snapshot: current.snapshot };
    const overview = queryKeys.miner.view(api.scope, "overview");
    const request = warm ? visible(qc, api, previous, false) : undefined;
    const controller = new AbortController();
    const { signal } = controller;
    const nextWatermark = changed;
    async function refresh() {
      if (request && request.tiles.length <= 12) {
        try {
          const frame = await api.viewport(cohort, request, signal);
          if (signal.aborted) return;
          if (frame.overview.watermark >= nextWatermark) {
            installViewport(qc, api, previous, request, frame);
            return;
          }
        } catch {
          // A changed scope, revoked permission or oversized frame must
          // reach the ordinary error and access checks below.
        }
      }
      if (!signal.aborted) void qc.invalidateQueries({ queryKey: overview });
    }
    void refresh();
    return () => controller.abort();
  }, [api, changed, current, identity, qc, warm]);
}

/** Move relative windows even when no new trace advances the project clock. */
export function useRollingWindow(
  api: MinerApi,
  filter: Filter,
  range: Range,
  enabled: boolean,
  apply: (next: Filter) => void,
) {
  const qc = useQueryClient();
  useEffect(() => {
    if (!enabled || range === "all" || range === "custom" || filter.selection)
      return;
    const controller = new AbortController();
    const { signal } = controller;
    let pending = false;
    async function advance() {
      const start = since(range);
      if (pending || document.hidden || start === filter.start) return;
      const next = { ...filter, start };
      const current = qc.getQueryData<Overview>(
        queryKeys.miner.view(api.scope, "overview", filter),
      );
      // Warm one coherent frame before changing the keys. Keep the same
      // camera and renderer even on a quiet project with a shrinking cohort.
      if (current) {
        const previous = { ...filter, snapshot: current.snapshot };
        const request = visible(qc, api, previous, false);
        if (request && request.tiles.length <= 12) {
          pending = true;
          try {
            const frame = await api.viewport(next, request, signal);
            if (!signal.aborted)
              installViewport(qc, api, previous, request, frame, next);
          } catch {
            // The ordinary overview and tile queries below surface errors
            // and handle a viewport that exceeds the combined byte limit.
          }
        }
      }
      if (!signal.aborted) apply(next);
    }
    const timer = window.setInterval(advance, 60000);
    document.addEventListener("visibilitychange", advance);
    return () => {
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", advance);
    };
  }, [api, apply, enabled, filter, qc, range]);
}
