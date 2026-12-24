import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import { useInfiniteQuery, useMutation, useQuery } from "@tanstack/react-query";
import {
  Activity,
  ArrowLeft,
  ArrowLeftRight,
  ChevronRight,
  Clock3,
  Focus,
  Map as MapIcon,
  Pickaxe,
  Table2,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/Button";
import { Tooltip } from "@/components/ui/Tooltip";
import { Skeleton } from "@/components/ui/Skeleton";
import { queryKeys } from "@/lib/query/keys";
import { httpCode } from "@/lib/api/miner";
import type {
  Filter,
  Issue,
  InboxLane,
  Kind,
  MinerApi,
  Overview,
  Point,
  Quality,
  Status,
  View,
} from "@/lib/api/miner";
import {
  Failure,
  Segments,
  compact,
  duration,
  flaggedGradient,
  labels,
  num,
  percent,
  stamp,
} from "./shared";
import { fitArea, HOME, type Camera } from "./geometry";
import {
  ExploreControls,
  ExplorerSelect,
  ResetButton,
  scorerFilter,
  Timeline,
} from "./ExploreControls";
import { previousPeriod, since, throughDay, type Range } from "./windows";
import { NodeTable, useNodes } from "./NodeTable";
import { AssessmentCoverage } from "./AssessmentCoverage";
import { NodeDrawer } from "./NodeDrawer";
import { Inbox } from "./Inbox";
import {
  tileQuery,
  useLiveViewport,
  usePublication,
  useRollingWindow,
} from "./useLiveViewport";
import type { MapProps } from "./Population";

function MapPlaceholder() {
  return (
    <div className="mn-map" role="status">
      <span className="sr-only">Loading map…</span>
      <Skeleton className="m-3 h-3 w-32 motion-reduce:animate-none" />
    </div>
  );
}

const Population = dynamic(() => import("./Population"), {
  ssr: false,
  loading: MapPlaceholder,
});
type Mode = "map" | "table" | "compare";
type Props = {
  api: MinerApi;
  status: Status;
  refresh: () => void;
};

function useCamera() {
  const [camera, setCamera] = useState(HOME);
  const frame = useRef(0);
  useEffect(() => () => cancelAnimationFrame(frame.current), []);
  const change = useCallback((next: Camera) => {
    cancelAnimationFrame(frame.current);
    setCamera(next);
  }, []);
  const fly = useCallback(
    (next: Camera) => {
      cancelAnimationFrame(frame.current);
      if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
        setCamera(next);
        return;
      }
      const start = performance.now();
      function paint(now: number) {
        const t = Math.min(1, (now - start) / 380);
        const s = t * t * (3 - 2 * t);
        const blend = (a: number, b: number) => a + (b - a) * s;
        setCamera({
          x: blend(camera.x, next.x),
          y: blend(camera.y, next.y),
          zoom: blend(camera.zoom, next.zoom),
        });
        if (t < 1) frame.current = requestAnimationFrame(paint);
      }
      frame.current = requestAnimationFrame(paint);
    },
    [camera],
  );
  return { camera, change, fly };
}

function useOverview(api: MinerApi, filter: Filter, enabled = true) {
  return useQuery({
    queryKey: queryKeys.miner.view(api.scope, "overview", filter),
    queryFn: ({ signal }) => api.overview(filter, signal),
    enabled,
    retry: false,
    staleTime: 12000,
    refetchOnWindowFocus: false,
  });
}
function useIssues(api: MinerApi, view: View, lane?: InboxLane) {
  useLiveViewport(api, view);
  return useInfiniteQuery({
    queryKey: queryKeys.miner.view(api.scope, "issues", { ...view, lane }),
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      api.issues(view, pageParam, signal, lane),
    getNextPageParam: (page) => page.cursor ?? undefined,
    enabled: !!view.snapshot,
    staleTime: Infinity,
    retry: false,
    gcTime: 30000,
  });
}

// Keep a single, project-local frame on screen while the requested filter
// loads. All queries use the requested filter and its own snapshot together.
function useFrame(
  api: MinerApi,
  filter: Filter,
  data: Overview | undefined,
  failed: boolean,
  mode: Mode,
  camera: Camera,
  lane?: InboxLane,
) {
  const view = { ...filter, snapshot: data?.snapshot ?? "" };
  const groups = useIssues(api, view, lane);
  const issues = useMemo(
    () => groups.data?.pages.flatMap((page) => page.items) ?? [],
    [groups.data],
  );
  const [previous, setPrevious] = useState<{
    filter: Filter;
    view: View;
    data: Overview;
    issues: Issue[];
  }>();
  // Filter changes return to the home tile. Leave zoomed tile selection to
  // the renderer, which knows the actual viewport bounds.
  const changing = !!previous && previous.data !== data;
  const warm = changing && !!data?.eligible && !failed;
  const map = warm && mode === "map" && camera.zoom === HOME.zoom;
  const tile = useQuery({ ...tileQuery(api, view, "0/0/0"), enabled: map });
  const table = warm && mode === "table";
  const nodes = useNodes(api, view, table);
  const error =
    failed ||
    groups.isError ||
    (map && tile.isError) ||
    (table && nodes.isError);
  const waiting =
    !data ||
    groups.isPending ||
    (map && tile.isPending) ||
    (table && nodes.isPending);
  if (error && previous) setPrevious(undefined);
  else if (
    !error &&
    data &&
    !waiting &&
    (changing || previous?.issues !== issues)
  )
    setPrevious({ filter, view, data, issues });
  if (previous && waiting && !error)
    return { ...previous, groups, refreshing: true };
  return { filter, view, data, issues, groups, refreshing: false };
}

function Summary({
  data,
  filter,
  change,
  refreshing,
}: {
  data: Overview;
  filter: Filter;
  change: (f: Partial<Filter>) => void;
  refreshing: boolean;
}) {
  const figures: [string, number, Quality?][] = [
    ["Eligible", data.eligible],
    ["Assessed", data.assessed],
    ["Flagged", data.counts.flagged, "flagged"],
    ["Uncertain", data.counts.uncertain, "uncertain"],
    ["Waiting", data.counts.waiting, "waiting"],
    ["Unavailable", data.counts.unavailable, "unavailable"],
  ];
  if (data.counts.stale) figures.push(["Stale", data.counts.stale, "stale"]);
  const queued = compact(data.queued);
  const queuedExact = num(data.queued);
  return (
    <div className="mn-ribbon" inert={refreshing}>
      {figures.map(([label, n, q]) => {
        if (label === "Assessed")
          return <AssessmentCoverage key={label} data={data} />;
        const count = compact(n);
        const exact = num(n);
        const value = (
          <>
            <span>{label}</span>
            <strong>
              <span aria-hidden="true">{count}</span>
              <span className="sr-only">{exact}</span>
            </strong>
          </>
        );
        return (
          <Tooltip
            className="mn-count-tooltip"
            side="bottom"
            key={label}
            content={`${exact} ${label.toLowerCase()}`}
          >
            {q ? (
              <button
                className={"mn-figure mn-" + q}
                aria-pressed={filter.quality === q}
                onClick={() =>
                  change({ quality: filter.quality === q ? undefined : q })
                }
              >
                {value}
              </button>
            ) : (
              <div
                className="mn-figure"
                tabIndex={count === exact ? undefined : 0}
              >
                {value}
              </div>
            )}
          </Tooltip>
        );
      })}
      <div className="mn-recency">
        <span>
          <Activity size={12} />
          {data.last_scan
            ? "Last scan " + stamp(data.last_scan)
            : "Awaiting first scan"}
        </span>
        <Tooltip
          className="mn-count-tooltip"
          side="bottom"
          content={queuedExact + " queued"}
        >
          <span tabIndex={queued === queuedExact ? undefined : 0}>
            <Clock3 size={12} />
            Queue lag {duration(data.lag_seconds)} ·
            <span aria-hidden="true">{queued} queued</span>
            <span className="sr-only">{queuedExact} queued</span>
          </span>
        </Tooltip>
      </div>
    </div>
  );
}

function CompareSummary({ data }: { data: Overview }) {
  const { counts, assessed, eligible } = data;
  const rate = assessed ? counts.flagged / assessed : null;
  const summary = (format: (n: number) => string) =>
    `${format(counts.flagged)}\u00a0flagged · ${format(assessed)}\u00a0assessed / ${format(eligible)}\u00a0eligible`;
  const exact = summary(num);
  const short = summary((n) => compact(n, 1_000));
  return (
    <div className="mn-cohort-summary">
      <span>
        <b>{percent(rate)}</b> of assessed flagged
      </span>
      {short === exact ? (
        <span>{exact}</span>
      ) : (
        <Tooltip className="mn-count-tooltip" content={exact}>
          <span tabIndex={0}>
            <span aria-hidden="true">{short}</span>
            <span className="sr-only">{exact}</span>
          </span>
        </Tooltip>
      )}
    </div>
  );
}

function ComparePane({
  props,
  filter,
  heading,
  options,
  choose,
  openIssue,
  inspect,
}: {
  props: MapProps;
  filter: Filter;
  heading: string;
  options?: string[];
  choose?: (value: string) => void;
  openIssue: (issue: Issue, filter: Filter) => void;
  inspect: (node: number, view: View) => void;
}) {
  const result = useOverview(props.api, filter);
  const { data, view, issues, refreshing } = useFrame(
    props.api,
    filter,
    result.data,
    result.isError,
    "map",
    props.camera,
  );
  return (
    <div className="mn-comparison" aria-busy={refreshing} inert={refreshing}>
      <div className="mn-between">
        {options && choose ? (
          <ExplorerSelect
            name={"Compare release " + heading}
            value={heading}
            choices={options.map((v) => [v, v])}
            onChange={choose}
          />
        ) : (
          <div className="mn-period-label">
            <strong>{heading}</strong>
            <span>
              {stamp(filter.start!)} – {stamp(filter.end!)}
            </span>
          </div>
        )}
        {data && <CompareSummary data={data} />}
      </div>
      {result.isError ? (
        <Failure error={result.error} retry={props.refresh} />
      ) : !data ? (
        <MapPlaceholder />
      ) : data.eligible ? (
        <Population
          {...props}
          release={heading}
          view={view}
          total={data.eligible}
          onSelect={undefined}
          onNode={(id) => inspect(id, view)}
          onIssue={(item) => openIssue(item, filter)}
          issues={issues}
        />
      ) : (
        <div className="mn-blank">No eligible executions in this cohort.</div>
      )}
    </div>
  );
}

export function Explorer({ api, status, refresh }: Props) {
  const [range, setRange] = useState<Range>("7d");
  const [filter, setFilter] = useState<Filter>(() => ({
    kind: status.policy?.trace_enabled ? "trace" : "session",
    start: since("7d"),
  }));
  const [mode, setMode] = useState<Mode>("map");
  const tableTrigger = useRef<Element | null>(null);
  const focusGrid = useCallback((grid: HTMLDivElement | null) => {
    if (!grid) return;
    // Only move focus on entry, and only if the user hasn't moved on while loading.
    const trigger = tableTrigger.current;
    tableTrigger.current = null;
    if (
      trigger &&
      document.activeElement === (trigger.isConnected ? trigger : document.body)
    )
      grid.focus({ preventScroll: true });
  }, []);
  const [links, setLinks] = useState(false);
  const [hover, setHover] = useState<string>();
  const [lane, setLane] = useState<InboxLane>("active");
  const [issue, setIssue] = useState<string>();
  const [node, setNode] = useState<number>();
  const [sourceNode, setSourceNode] = useState<number>();
  const pendingFocus = useRef<string | undefined>(undefined);
  const [step, setStep] = useState<number | null>(null);
  const [play, setPlay] = useState(false);
  const [drawing, setDrawing] = useState(false);
  const [releaseA, setReleaseA] = useState("");
  const [releaseB, setReleaseB] = useState("");
  const [comparison, setComparison] = useState<"releases" | "time">("releases");
  const [comparisonView, setComparisonView] = useState<View>();
  const byTime = mode === "compare" && comparison === "time";
  const byRelease = mode === "compare" && comparison === "releases";
  const windows = byTime ? previousPeriod(filter, range) : null;
  const rootFilter = windows?.current ?? filter;
  const controller = useCamera();
  const root = useOverview(api, rootFilter);
  const trend = root.data?.trend ?? [];
  const played = step !== null ? trend[step] : null;
  const current = played ? throughDay(rootFilter, played.date) : rootFilter;
  const result = useOverview(api, current, !!played);
  const expired = root.isError || result.isError;
  const {
    data,
    view,
    issues,
    groups,
    refreshing,
    filter: displayedFilter,
  } = useFrame(
    api,
    current,
    played ? result.data : root.data,
    expired,
    mode,
    controller.camera,
    lane === "active" ? undefined : lane,
  );
  const timeline = played ? root.data : data;
  const chosen = issues.find((item) => item.id === issue);
  const extra = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "issue", { ...view, id: issue }),
    queryFn: ({ signal }) => api.issue(view, issue!, signal),
    enabled: !!(
      view.snapshot &&
      issue &&
      !chosen &&
      !groups.isPending &&
      !refreshing
    ),
    retry: false,
  });
  const focus = chosen ?? extra.data;
  // A related issue from the drawer can live outside the first inbox page.
  // Once resolved, center it once. A live refresh must preserve the camera.
  const { fly } = controller;
  useEffect(() => {
    if (!focus || focus.id !== pendingFocus.current) return;
    pendingFocus.current = undefined;
    const [x, y] = focus.focus_position ?? focus.anchor;
    fly({ x, y, zoom: 2.15 });
  }, [focus, fly]);
  const selection = useMutation({
    mutationFn: ({
      points,
      layout,
      follow,
    }: {
      points: Point[];
      layout: number;
      follow?: boolean;
    }) => api.select(view, points, follow ? layout : undefined),
  });
  const trackArea = !!filter.selection && !!selection.data?.follow_updates;
  const updates = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "changes", {
      ...rootFilter,
      after: root.data?.watermark,
    }),
    queryFn: ({ signal }) =>
      api.changes(rootFilter, root.data!.watermark, signal),
    enabled: !!root.data && !play && !drawing && !selection.isPending,
    initialData: root.data
      ? {
          snapshot: root.data.snapshot,
          watermark: root.data.watermark,
          invalidate: [] as string[],
        }
      : undefined,
    refetchOnWindowFocus: false,
    refetchInterval: 15000,
    staleTime: 14000,
    retry: false,
  });
  usePublication(
    api,
    rootFilter,
    root.data,
    !drawing && !play && !selection.isPending && (!selection.data || trackArea)
      ? updates.data?.watermark
      : undefined,
    mode === "map" && step === null,
  );
  const [expiredArea, setExpiredArea] = useState<string>();
  useEffect(() => {
    if (!selection.data) return;
    const { handle } = selection.data;
    const timer = window.setTimeout(
      () => setExpiredArea(handle),
      Math.max(
        0,
        selection.submittedAt + selection.data.expires_in * 1000 - Date.now(),
      ),
    );
    return () => window.clearTimeout(timer);
  }, [selection.data, selection.submittedAt]);
  useEffect(() => {
    if (!play || !trend.length || !data || refreshing) return;
    const timer = setTimeout(() => {
      if (step === null || step >= trend.length - 1) {
        setPlay(false);
        setStep(null);
      } else setStep(step + 1);
    }, 1350);
    return () => clearTimeout(timer);
  }, [play, step, trend.length, data, refreshing]);
  function select(item?: Issue) {
    pendingFocus.current = undefined;
    setSourceNode(undefined);
    if (!item && filter.issue) change({ issue: undefined });
    setIssue(item?.id);
    setHover(undefined);
    if (item) {
      const [x, y] = item.focus_position ?? item.anchor;
      controller.fly({ x, y, zoom: 2.15 });
    } else controller.fly(HOME);
  }
  function change(values: Partial<Filter>, nextRange?: Range) {
    if (nextRange) setRange(nextRange);
    setStep(null);
    setPlay(false);
    setHover(undefined);
    setSourceNode(undefined);
    setComparisonView(undefined);
    setNode(undefined);
    pendingFocus.current = undefined;
    setFilter((old) => ({ ...old, selection: undefined, ...values }));
    setIssue("issue" in values ? values.issue : filter.issue);
    if (!("selection" in values)) {
      selection.reset();
      controller.change(HOME);
    }
  }
  useRollingWindow(
    api,
    filter,
    range,
    mode !== "compare" &&
      !play &&
      step === null &&
      !drawing &&
      !node &&
      !selection.isPending &&
      !selection.data &&
      !selection.error,
    setFilter,
  );
  function reset() {
    selection.reset();
    setRange("7d");
    setLane("active");
    setFilter({ kind: filter.kind, start: since("7d") });
    pendingFocus.current = undefined;
    setSourceNode(undefined);
    setStep(null);
    setPlay(false);
    setIssue(undefined);
    setHover(undefined);
    setNode(undefined);
    setLinks(false);
    controller.fly(HOME);
  }
  function setKind(kind: Kind) {
    selection.reset();
    change({
      kind,
      workflow: undefined,
      metric: undefined,
      quality: undefined,
      issue: undefined,
      release: undefined,
      environment: undefined,
      ...scorerFilter(),
    });
    setLinks(false);
  }
  const elapsed = !!expiredArea && expiredArea === selection.data?.handle;
  const areaExpired =
    !!filter.selection &&
    (elapsed ||
      httpCode(updates.error) === 409 ||
      httpCode(root.error) === 409);
  const beforeArea = useRef<Camera>(HOME);
  function isolateArea(handle: string, points: Point[]) {
    if (!filter.selection) beforeArea.current = controller.camera;
    change({ selection: handle });
    controller.fly(fitArea(points));
  }
  function clearArea() {
    selection.reset();
    if (!filter.selection) return;
    change({ selection: undefined });
    controller.fly(beforeArea.current);
  }
  function followOutline() {
    if (!selection.variables) return;
    selection.mutate(
      { ...selection.variables, follow: true },
      {
        onSuccess: (area, request) => isolateArea(area.handle, request.points),
      },
    );
  }
  const o = root.data ?? data;
  const releases = o?.releases ?? [];
  const a = releases.includes(releaseA)
    ? releaseA
    : (releases.find((r, i) => i > 0 && r !== releaseB) ??
      releases.find((r) => r !== releaseB) ??
      "");
  const b =
    releaseB !== a && releases.includes(releaseB)
      ? releaseB
      : (releases.find((r) => r !== a) ?? "");
  const compareProps = {
    openIssue: (item: Issue, cohort: Filter) => {
      setMode("map");
      change(cohort, cohort.end ? "custom" : range);
      select(item);
    },
    inspect: (id: number, scope: View) => {
      setComparisonView(scope);
      setNode(id);
    },
  };
  function chooseMode(next: Mode) {
    tableTrigger.current =
      next === "table" && mode !== "table" ? document.activeElement : null;
    if (next === "compare") {
      change(comparison === "releases" ? { release: undefined } : {});
      setReleaseA("");
      setReleaseB("");
    }
    setMode(next);
  }
  const table = () => chooseMode("table");
  function showRelatedIssue(id: string) {
    setNode(undefined);
    setMode("map");
    const leaveIsolation = filter.issue && filter.issue !== id;
    const item =
      !comparisonView && !leaveIsolation && issues.find((i) => i.id === id);
    if (comparisonView) {
      const { start, end, release } = comparisonView;
      change({ start, end, release, issue: undefined }, end ? "custom" : range);
    } else if (leaveIsolation) change({ issue: undefined });
    if (item) select(item);
    else {
      pendingFocus.current = id;
      setIssue(id);
    }
    setSourceNode(node);
  }
  const filtered = !!(
    filter.quality ||
    filter.workflow ||
    filter.spec ||
    filter.release ||
    filter.environment ||
    filter.metric ||
    filter.selection ||
    filter.issue ||
    range !== "7d"
  );
  const map: MapProps = {
    api,
    view,
    total: data?.eligible ?? 0,
    issues: focus && !chosen ? [focus, ...issues] : issues,
    hover: hover ?? issue,
    selected: node,
    sourceNode: mode === "map" && focus && !refreshing ? sourceNode : undefined,
    ...controller,
    links: links && view.kind === "trace",
    onIssue: select,
    onNode: setNode,
    outline:
      !elapsed && mode === "map" ? selection.variables?.points : undefined,
    onSelect:
      !filter.selection && !play && step === null && data
        ? (points) => selection.mutate({ points, layout: data.layout })
        : undefined,
    onTable: table,
    refresh,
  };
  const hasSelection = !!(
    selection.data ||
    selection.error ||
    selection.isPending ||
    filter.selection
  );
  const canReset = !!(filtered || issue || hasSelection);
  // Recovery actions must stay accessible even when the workspace is missing.
  const separateRow =
    areaExpired || expired || !data || extra.isError || selection.isError;
  const areaSummary =
    selection.data &&
    `${num(selection.data.total)} selected · ${num(selection.data.counts.flagged ?? 0)} flagged`;
  const breadcrumbs = canReset && (
    <div className="mn-breadcrumbs">
      {hasSelection && (
        <div className="mn-area-actions">
          {selection.isPending && <span role="status">Counting area…</span>}
          {elapsed && !filter.selection && <span>Selection expired.</span>}
          {selection.data && !filter.selection && !elapsed && (
            <>
              <strong title={areaSummary}>
                <span aria-hidden="true">
                  {compact(selection.data.total, 1_000)}
                  <span className="mn-area-caption"> selected</span>
                  <span className="mn-area-flags">
                    {" "}
                    · {compact(selection.data.counts.flagged ?? 0, 1_000)}{" "}
                    flagged
                  </span>
                </span>
                <span className="sr-only">{areaSummary}</span>
              </strong>
              <Button
                variant="secondary"
                size="sm"
                className="border-warning/30 px-2 text-warning hover:border-warning/60"
                aria-label="Isolate selection"
                title="Isolate selection"
                onClick={() =>
                  isolateArea(
                    selection.data!.handle,
                    selection.variables!.points,
                  )
                }
              >
                <Focus size={13} />
                <span>
                  Isolate<span> selection</span>
                </span>
              </Button>
            </>
          )}
          {filter.selection && !areaExpired && (
            <span title="2 min limit">
              {trackArea ? "Live area" : "Selected area"}
              <span className="mn-area-flags"> · 2 min limit</span>
            </span>
          )}
          {httpCode(selection.error) === 409 &&
          data &&
          selection.variables &&
          !selection.variables.follow ? (
            <>
              <span role="status">The map changed while you selected.</span>
              <button className="mn-btn" onClick={followOutline}>
                Follow this area live
              </button>
            </>
          ) : (
            selection.error && <Failure error={selection.error} retry={reset} />
          )}
          <Button
            variant="secondary"
            size="sm"
            className="border-warning/30 px-2 text-warning hover:border-warning/60"
            onClick={clearArea}
            aria-label="Clear selection"
            title="Clear selection (Esc)"
          >
            <X size={13} />{" "}
            <span>
              Clear<span> selection</span>
            </span>
          </Button>
        </div>
      )}
      {sourceNode !== undefined && (
        <Button
          variant="back"
          size="sm"
          className="px-2"
          onClick={() => setNode(sourceNode)}
          aria-label={`Reopen ${view.kind} #${sourceNode}`}
        >
          <ArrowLeft size={13} />
          {view.kind === "trace" ? "Trace" : "Session"} #{sourceNode}
        </Button>
      )}
      {focus && (
        <>
          <ChevronRight size={13} />
          <span>
            {filter.issue ? "Isolated · " : ""}
            {focus.label}
          </span>
        </>
      )}
      {filter.workflow && (
        <button onClick={() => change({ workflow: undefined })}>
          Workflow · {filter.workflow}
          <X size={12} />
        </button>
      )}
      {range === "custom" && filter.start && filter.end && (
        <button
          onClick={() => change({ start: since("7d"), end: undefined }, "7d")}
        >
          {stamp(filter.start)} – {stamp(filter.end)}
          <X size={12} />
        </button>
      )}
      {filter.spec && (
        <button onClick={() => change(scorerFilter())}>
          Policy {filter.policy_version} · {filter.spec.slice(0, 8)}{" "}
          <X size={12} />
        </button>
      )}
      {filter.quality && (
        <button onClick={() => change({ quality: undefined })}>
          {labels[filter.quality]} <X size={12} />
        </button>
      )}
      {filter.metric && (
        <button onClick={() => change({ metric: undefined })}>
          {filter.metric.replaceAll("_", " ")} <X size={12} />
        </button>
      )}
      {extra.isError && issue && (
        <button onClick={() => select()}>
          This issue is outside the current view. Clear <X size={12} />
        </button>
      )}
    </div>
  );
  return (
    <>
      <div className="mn-toolbar">
        <Segments<Kind>
          name="Target"
          value={filter.kind}
          onChange={setKind}
          choices={[
            ["trace", "Traces"],
            ["session", "Sessions"],
          ]}
        />
        <ExploreControls
          filter={filter}
          overview={o}
          range={range}
          comparingReleases={byRelease}
          links={links}
          setLinks={setLinks}
          change={change}
          reset={reset}
        />
        <ResetButton reset={reset} disabled={!canReset} />
      </div>
      {separateRow && breadcrumbs}
      {areaExpired ? (
        <div className="mn-empty" role="status">
          <h3>This selection expired</h3>
          <p>The map changed or the two-minute limit passed.</p>
          {!elapsed && selection.variables && !selection.variables.follow && (
            <button className="mn-btn" onClick={followOutline}>
              Follow this area live
            </button>
          )}
          <button className="mn-btn" onClick={clearArea}>
            Return to the map
          </button>
        </div>
      ) : expired ? (
        <Failure
          error={root.error ?? result.error}
          retry={filter.selection ? reset : refresh}
        />
      ) : !data ? (
        <>
          <div className="mn-ribbon" aria-hidden="true">
            {Array.from({ length: 7 }, (_, i) => (
              <Skeleton
                key={i}
                className="my-2 h-3 w-20 max-w-full motion-reduce:animate-none"
              />
            ))}
          </div>
          <div className="mn-workspace">
            <div className="mn-explorer">
              <div className="mn-visual-head">
                <Skeleton className="h-3 w-24 motion-reduce:animate-none" />
              </div>
              <MapPlaceholder />
            </div>
            <div className="mn-inbox">
              <Skeleton className="m-4 h-3 w-24 motion-reduce:animate-none" />
            </div>
          </div>
        </>
      ) : (
        <>
          <Summary
            data={data}
            filter={view}
            change={change}
            refreshing={refreshing}
          />
          {updates.isError && <Failure error={updates.error} retry={refresh} />}
          {refreshing && (
            <span role="status" className="sr-only">
              Updating results…
            </span>
          )}
          <div
            className={"mn-workspace mn-view-" + mode}
            aria-busy={refreshing}
            inert={refreshing}
          >
            <div className="mn-explorer">
              <div className="mn-visual-head">
                <h3
                  title={
                    mode === "table"
                      ? undefined
                      : "Positions are stable by issue and target. Distance across groups has no statistical meaning."
                  }
                >
                  {view.kind === "trace" ? "Trace" : "Session"}{" "}
                  {mode === "table" ? "table" : "map"}
                </h3>
                {!separateRow && breadcrumbs}
                {mode === "compare" && (
                  <ExplorerSelect<"releases" | "time">
                    name="Compare by"
                    value={comparison}
                    choices={[
                      ["releases", "Releases"],
                      ["time", "Previous period"],
                    ]}
                    onChange={(kind) => {
                      setComparison(kind);
                      change(kind === "releases" ? { release: undefined } : {});
                    }}
                  />
                )}
                <Segments<Mode>
                  name="View"
                  value={mode}
                  onChange={chooseMode}
                  choices={[
                    [
                      "map",
                      <>
                        <MapIcon size={13} />
                        Map
                      </>,
                    ],
                    [
                      "table",
                      <>
                        <Table2 size={13} />
                        Table
                      </>,
                    ],
                    [
                      "compare",
                      <>
                        <ArrowLeftRight size={13} />
                        Compare
                      </>,
                    ],
                  ]}
                />
              </div>
              {mode === "compare" ? (
                byTime ? (
                  windows ? (
                    <div className="mn-compare">
                      <ComparePane
                        {...compareProps}
                        props={map}
                        filter={windows.earlier}
                        heading="Previous period"
                      />
                      <ComparePane
                        {...compareProps}
                        props={map}
                        filter={windows.current}
                        heading="Selected period"
                      />
                    </div>
                  ) : (
                    <div className="mn-empty">
                      <Clock3 size={24} />
                      <strong>Choose a time range</strong>
                      <p>
                        Use a finite range to compare the preceding interval of
                        equal length.
                      </p>
                    </div>
                  )
                ) : releases.length >= 2 ? (
                  <div className="mn-compare">
                    <ComparePane
                      props={map}
                      {...compareProps}
                      filter={{ ...displayedFilter, release: a }}
                      heading={a}
                      choose={setReleaseA}
                      options={releases.filter((r) => r !== b)}
                    />
                    <ComparePane
                      props={map}
                      {...compareProps}
                      filter={{ ...displayedFilter, release: b }}
                      heading={b}
                      choose={setReleaseB}
                      options={releases.filter((r) => r !== a)}
                    />
                  </div>
                ) : (
                  <div className="mn-empty">
                    <ArrowLeftRight size={24} />
                    <strong>Two releases needed</strong>
                    <p>
                      Set release on each trace to compare cohorts with the same
                      filters and map layout.
                    </p>
                  </div>
                )
              ) : !data.eligible ? (
                <div className="mn-empty">
                  <Pickaxe size={30} />
                  <h3>
                    {filtered
                      ? "No matching executions"
                      : status.state === "RUNNING"
                        ? "Waiting for eligible activity"
                        : "No retained assessments"}
                  </h3>
                  <p>
                    {filtered
                      ? "Change the filters or widen the time range."
                      : filter.kind === "session"
                        ? "Settled conversations appear here when session checks are enabled."
                        : "Your map will fill as new task traces arrive. Unassessed work stays separate from passed checks."}
                  </p>
                  {filtered && <ResetButton reset={reset} />}
                </div>
              ) : mode === "table" ? (
                <NodeTable
                  key={JSON.stringify(displayedFilter)}
                  gridRef={focusGrid}
                  api={api}
                  view={view}
                  total={data.eligible}
                  open={setNode}
                  refresh={refresh}
                />
              ) : (
                <Population
                  {...map}
                  onDrawingChange={setDrawing}
                  onClearSelection={clearArea}
                />
              )}
              {data.eligible > 0 && mode !== "table" && (
                <div className="mn-legend">
                  <span>
                    <i />
                    Passed
                  </span>
                  <span>
                    <i style={{ background: flaggedGradient }} />
                    Flagged
                  </span>
                  <span>
                    <i />
                    Unassessed or uncertain
                  </span>
                  <small>
                    {view.kind === "trace"
                      ? "One point per trace at detail zoom"
                      : "One point per conversation at detail zoom"}
                  </small>
                </div>
              )}
              {!filter.selection && !byTime && (
                <Timeline
                  steps={timeline?.trend ?? []}
                  scorers={timeline?.scorers ?? []}
                  step={step}
                  play={play}
                  seek={(n) => {
                    setPlay(false);
                    setStep(n);
                  }}
                  toggle={() => {
                    if (!play && (step === null || step === trend.length - 1))
                      setStep(0);
                    setPlay(!play);
                  }}
                />
              )}
            </div>
            {mode !== "compare" && (
              <Inbox
                api={api}
                flagged={data.counts.flagged}
                lane={lane}
                setLane={(next) => {
                  setLane(next);
                  setHover(undefined);
                }}
                view={view}
                issues={issues}
                loading={!refreshing && groups.isPending}
                error={groups.error}
                next={
                  groups.hasNextPage ? () => groups.fetchNextPage() : undefined
                }
                focus={focus}
                select={select}
                hover={setHover}
                inspect={setNode}
                isolate={(item) => {
                  if (filter.issue) select();
                  else {
                    change({ issue: item.id });
                    select(item);
                  }
                }}
                refresh={refresh}
              />
            )}
          </div>
          {mode === "compare" && focus && (
            <button className="mn-link" onClick={() => setMode("map")}>
              Explore {focus.label}
              <ChevronRight size={13} />
            </button>
          )}
          {node !== undefined && (
            <NodeDrawer
              api={api}
              id={node}
              view={comparisonView ?? view}
              links={links}
              onClose={() => {
                setComparisonView(undefined);
                setNode(undefined);
              }}
              inspect={setNode}
              showIssue={showRelatedIssue}
            />
          )}
        </>
      )}
    </>
  );
}
