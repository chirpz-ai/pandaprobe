"use client";

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useId,
  type PointerEvent as ReactPointerEvent,
  type KeyboardEvent,
} from "react";
import {
  useQueries,
  useQuery,
  type UseQueryResult,
} from "@tanstack/react-query";
import { Deck, OrthographicView } from "@deck.gl/core";
import { CanvasSurface, hardwareWebGL, type Scene } from "./canvas";
import {
  Focus,
  Lasso,
  Minus,
  Plus,
  Tags,
  TriangleAlert,
  X,
} from "lucide-react";
import type {
  Bounds,
  Issue,
  Metric,
  MinerApi,
  Point,
  View,
} from "@/lib/api/miner";
import { queryKeys } from "@/lib/query/keys";
import { tileQuery } from "./useLiveViewport";
import {
  family,
  MetricIcon,
  num,
  labels,
  colors,
  Failure,
  byMask,
  duration,
} from "./shared";
import {
  attributes,
  PopulationLayer,
  sessionLayer,
  selectedLayer,
  type Segment,
} from "./layers";
import {
  HOME,
  WORLD,
  clamp,
  densityLayer,
  footprint,
  groupScale,
  hit,
  indexPoints,
  issuePoints,
  project,
  quantize,
  tilesFor,
  zoomAt,
  type Camera,
  type Size,
  type Hit,
  type Tile,
} from "./geometry";
import { MapLabels } from "./MapLabels";
import { backgroundPaths, pathFor, segments } from "./paths";

export type MapProps = {
  api: MinerApi;
  view: View;
  total: number;
  issues: Issue[];
  hover?: string;
  selected?: number;
  sourceNode?: number;
  camera: Camera;
  change: (camera: Camera) => void;
  fly: (camera: Camera) => void;
  links: boolean;
  release?: string;
  onIssue: (item: Issue) => void;
  onNode: (id: number) => void;
  outline?: Point[];
  onSelect?: (polygon: Point[]) => void;
  onClearSelection?: () => void;
  onDrawingChange?: (active: boolean) => void;
  onTable: () => void;
  refresh: () => void;
};
function combine(result: UseQueryResult<Tile>[]) {
  return {
    tiles: result.flatMap((q) => (q.data ? [q.data] : [])),
    loading: result.some((q) => q.isPending),
    error: result.find((q) => q.error)?.error,
  };
}
type Drag = { start: Point; last: Point; camera: Camera; distance: number };
type Pick = Hit & { at: Point; edge?: Segment };
const empty: Segment[] = [];
const noPositions: Point[] = [];

function Tooltip({
  pick,
  size,
  issues,
}: {
  pick: Pick;
  size: Size;
  issues: Issue[];
}) {
  const { metric, quality, mask, aggregate, value } = pick;
  const issue = issues.find((i) => i.id === pick.issue);
  const names = byMask(mask);
  const style = {
    ...(metric ? colors(metric) : {}),
    left: clamp(pick.at[0] + 14, 6, size.width - 224),
    top: clamp(pick.at[1] + 13, 6, size.height - (pick.bin ? 207 : 122)),
  };
  return (
    <div className="mn-point-tip" style={style}>
      {pick.bin ? (
        <>
          <strong>{num(pick.bin.total)} in this bin</strong>
          {Object.entries(pick.bin.counts).map(([s, n]) => (
            <div className="mn-between" key={s}>
              <span>{labels[s as keyof typeof labels]}</span>
              <b>{num(n)}</b>
            </div>
          ))}
          {metric && (
            <p className="mn-tone">
              {pick.severe ? "High severity · " : ""}
              {family[metric].name}
            </p>
          )}
          <p>Density bin · click to zoom</p>
        </>
      ) : pick.edge ? (
        <>
          <strong>
            Turn {pick.edge.edge[2]} → {pick.edge.edge[2] + 1}
          </strong>
          <p>
            {duration(pick.edge.edge[3] / 1000)} between starts
            {pick.edge.edge[4] ? " · overlapping" : ""}
          </p>
        </>
      ) : (
        <>
          <div className="mn-row">
            {metric && <MetricIcon metric={metric} />}
            <strong>
              {aggregate
                ? num(value) + " " + labels[quality].toLowerCase()
                : labels[quality] + " · #" + value}
            </strong>
          </div>
          {metric && (
            <p className="mn-tone">{issue?.label ?? family[metric].name}</p>
          )}
          {names.length > 1 && (
            <p>
              {names.length} flags ·{" "}
              {names.map((m) => family[m].name).join(", ")}
            </p>
          )}
          <p>
            {aggregate ? "Density bin · click to zoom" : "Click to inspect"}
          </p>
        </>
      )}
    </div>
  );
}

export default function Population({
  api,
  view,
  total,
  issues,
  hover,
  selected,
  sourceNode,
  camera,
  change,
  fly,
  links,
  release,
  onIssue,
  onNode,
  outline,
  onSelect,
  onClearSelection,
  onDrawingChange,
  onTable,
  refresh,
}: MapProps) {
  const help = useId();
  const host = useRef<HTMLDivElement>(null);
  const canvas = useRef<HTMLCanvasElement>(null);
  const deck = useRef<Deck<OrthographicView> | null>(null);
  const basic = useRef<CanvasSurface | null>(null);
  const [size, setSize] = useState<Size>({ width: 1, height: 1 });
  const [failure, setFailure] = useState(false);
  const [hitAt, setPick] = useState<Pick & { snapshot: string }>();
  const pick = hitAt?.snapshot === view.snapshot ? hitAt : undefined;
  const [drawing, setDrawing] = useState(false);
  useEffect(() => {
    if (!drawing || !onDrawingChange) return;
    onDrawingChange(true);
    return () => onDrawingChange(false);
  }, [drawing, onDrawingChange]);
  const [polygon, setPolygon] = useState<Point[]>([]);
  // Isolating an area removes the button that had focus. Keep map shortcuts
  // available without stealing focus from a filter or an open dialog.
  useEffect(() => {
    if (view.selection && document.activeElement === document.body)
      host.current?.focus({ preventScroll: true });
  }, [view.selection]);
  const [showLabels, setShowLabels] = useState(true);
  const drag = useRef<Drag | null>(null);
  const pointers = useRef(new Map<number, Point>());
  const renderFrame = useRef<number>(0);
  const projection = project(camera, size);
  const { bounds, world, pixel } = projection;
  const [x0, y0, x1, y1] = bounds;
  const keys = tilesFor(total, camera.zoom, bounds);
  const { tiles, loading, error } = useQueries({
    queries: keys.map((tile) => ({
      ...tileQuery(api, view, tile),
      enabled: size.width > 1 && !failure,
    })),
    combine,
  });
  const bins = tiles.some((t) => t.header.aggregate);
  const index = useMemo(() => indexPoints(tiles), [tiles]);
  // Only a loaded, individual execution can be marked. Bin values are counts.
  const sourcePoint =
    sourceNode === undefined ? undefined : index.get(sourceNode);
  const marker = sourcePoint && pixel(sourcePoint);
  const isolated = useMemo(
    () =>
      view.issue &&
      !view.selection &&
      !release &&
      !bins &&
      index.size === total &&
      total > 1
        ? footprint(index.values())
        : undefined,
    [view.issue, view.selection, release, bins, index, total],
  );
  // Only frame on entry. Polling and link updates must preserve pan and zoom.
  const framed = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (!view.issue) framed.current = undefined;
    else if (isolated && framed.current !== view.issue) {
      framed.current = view.issue;
      fly(isolated.camera);
    }
  }, [view.issue, isolated, fly]);

  const [linkBounds, setLinkBounds] = useState<Bounds>([0, 0, WORLD, WORLD]);
  useEffect(() => {
    if (!links) return;
    const handle = setTimeout(() => setLinkBounds([x0, y0, x1, y1]), 160);
    return () => clearTimeout(handle);
  }, [links, x0, x1, y0, y1]);
  const connections = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "links", { ...view, linkBounds }),
    queryFn: ({ signal }) =>
      api.links(view, linkBounds, undefined, undefined, signal),
    enabled: links && !bins && !loading && view.kind === "trace",
    staleTime: Infinity,
    gcTime: 10000,
    retry: false,
  });
  const [held, setHeld] = useState<number>();
  const pointer = links && pick && !pick.aggregate ? pick.value : undefined;
  useEffect(() => {
    if (!pointer) return;
    const timer = setTimeout(() => setHeld(pointer), 180);
    return () => clearTimeout(timer);
  }, [pointer]);
  const focus = selected ?? (held === pointer ? held : undefined);
  const path = useQuery({
    queryKey: queryKeys.miner.view(api.scope, "path", {
      ...view,
      focus,
      linkBounds,
    }),
    queryFn: ({ signal }) =>
      api.links(view, linkBounds, focus, undefined, signal),
    enabled: !!(
      focus &&
      links &&
      !bins &&
      view.kind === "trace" &&
      index.has(focus)
    ),
    staleTime: Infinity,
    gcTime: 10000,
    retry: false,
  });
  const lines = useMemo(
    () =>
      links && !bins && connections.data
        ? segments(connections.data.edges, index)
        : empty,
    [connections.data, links, bins, index],
  );
  const background = useMemo(
    () =>
      backgroundPaths(
        lines,
        size.width,
        size.height,
        projection.xScale,
        projection.yScale,
      ),
    [lines, size, projection.xScale, projection.yScale],
  );
  const highlight = useMemo(() => {
    if (!links || bins) return empty;
    if (path.data && focus)
      return pathFor(focus, segments(path.data.edges, index));
    return pathFor(selected ?? pointer, lines);
  }, [links, bins, path.data, focus, selected, index, pointer, lines]);
  const visible = useMemo(() => tiles.map(densityLayer), [tiles]);
  const buffers = useMemo(
    () => visible.map((tile) => attributes(tile, total)),
    [visible, total],
  );
  const focusMetric = hover
    ? issues.find((item) => item.id === hover)?.family
    : undefined;
  const accent = focusMetric ? family[focusMetric].color : undefined;
  const hovered = useMemo(() => {
    if (!hover || !accent || hover === view.issue) return noPositions;
    return issuePoints(tiles, hover);
  }, [hover, view.issue, accent, tiles]);
  const hoverSpacing = useMemo(() => footprint(hovered).spacing, [hovered]);
  const tick = Math.round(camera.zoom * 8) / 8;
  const scene = useMemo<Scene>(() => {
    const ideal = clamp(
      (total > 20000
        ? 0.71
        : total > 8000
          ? 0.86
          : total < 1500
            ? 1.1 + 1.7 * (1 - Math.sqrt(total / 1500))
            : 1.05) +
        tick * 0.31,
      0.65,
      3.4,
    );
    const scale = isolated
      ? groupScale(
          ideal,
          isolated.spacing,
          projection.xScale,
          projection.yScale,
        )
      : ideal;
    const hoverScale = groupScale(
      ideal,
      hoverSpacing,
      projection.xScale,
      projection.yScale,
    );
    const dots = [
      selected && index.get(selected),
      pick && !pick.edge && [pick.x, pick.y],
    ].filter(Boolean) as Point[];
    const outline = highlight.length
      ? [highlight[0].a, ...highlight.map((l) => l.b)]
      : [];
    return {
      points: buffers.map((data, i) => ({
        tile: visible[i],
        data,
        radiusScale: visible[i].header.aggregate
          ? clamp(
              (Math.min(projection.xScale, projection.yScale) *
                (visible[i].header.bounds[2] - visible[i].header.bounds[0])) /
                64 /
                13,
              0.4,
              1.8,
            )
          : scale,
      })),
      paths: highlight.length ? highlight : background,
      focus: !!highlight.length,
      dim: !!(hovered.length || highlight.length),
      rings: [
        { positions: hovered, radius: hoverScale * 2.2, id: "issue", accent },
        { positions: outline, radius: 5.5, id: "conversation" },
        { positions: dots, radius: scale * 2.5 + 3, id: "selected" },
      ].filter((ring) => ring.positions.length),
    };
  }, [
    total,
    tick,
    index,
    selected,
    pick,
    highlight,
    background,
    buffers,
    visible,
    hovered,
    isolated,
    hoverSpacing,
    accent,
    projection.xScale,
    projection.yScale,
  ]);

  useEffect(() => {
    const parent = host.current;
    const element = canvas.current;
    if (!parent || !element) return;
    const observer = new ResizeObserver(([entry]) =>
      setSize({
        width: entry.contentRect.width,
        height: entry.contentRect.height,
      }),
    );
    observer.observe(parent);
    let disposed = false;
    const lost = () => {
      if (!disposed) setFailure(true);
    };
    element.addEventListener("webglcontextlost", lost);
    try {
      if (!hardwareWebGL()) {
        basic.current = new CanvasSurface(element);
      } else {
        element.dataset.renderer = "webgl2";
        if (
          !element.getContext("webgl2", {
            alpha: true,
            antialias: true,
            preserveDrawingBuffer: false,
          })
        )
          throw new Error("WebGL 2 unavailable");
        const surface = new Deck<OrthographicView>({
          canvas: element,
          width: "100%",
          height: "100%",
          views: new OrthographicView({ id: "miner", flipY: true }),
          controller: false,
          useDevicePixels: Math.min(2, window.devicePixelRatio),
          getCursor: () => "inherit",
          onLoad: () => {
            element.tabIndex = -1;
            element.dataset.ready = "true";
          },
          onError: (err) => {
            console.error("Miner renderer", err);
            lost();
          },
        });
        deck.current = surface;
      }
    } catch {
      requestAnimationFrame(lost);
    }
    return () => {
      disposed = true;
      observer.disconnect();
      cancelAnimationFrame(renderFrame.current);
      element.removeEventListener("webglcontextlost", lost);
      deck.current?.finalize();
      deck.current = null;
      basic.current?.close();
      basic.current = null;
    };
  }, []);
  useEffect(() => {
    if (basic.current) {
      try {
        basic.current.paint(camera, size, scene);
      } catch {
        const id = requestAnimationFrame(() => setFailure(true));
        return () => cancelAnimationFrame(id);
      }
      return;
    }
    const { points, dim, paths, focus, rings } = scene;
    deck.current?.setProps({
      viewState: project(camera, size).viewState,
      layers: [
        paths.length ? sessionLayer(paths, focus) : null,
        ...points.map(
          ({ tile, data, radiusScale }) =>
            new PopulationLayer({
              id: "tile:" + tile.key,
              buffers: data,
              radiusScale,
              dim,
              pickable: true,
            }),
        ),
        ...rings.map(({ positions, radius, id, accent }) =>
          selectedLayer(positions, radius, id, accent),
        ),
      ],
    });
  }, [camera, size, scene]);

  const pickAt = useCallback(
    (point: Point): Pick | undefined => {
      if (failure || canvas.current?.dataset.ready !== "true") return;
      const nearest = basic.current?.pick(point);
      if (nearest && "tile" in nearest)
        return { ...hit(nearest.tile, nearest.index), at: point };
      const info = deck.current?.pickObject({
        x: point[0],
        y: point[1],
        radius: 4,
      });
      const line =
        nearest?.edge ??
        (info?.layer &&
        info.index >= 0 &&
        (info.layer.id === "paths" || info.layer.id === "focus")
          ? (info.object as Segment)
          : undefined);
      if (line) {
        return {
          edge: line,
          at: point,
          value: line.edge[0],
          x: line.a[0],
          y: line.a[1],
          aggregate: false,
          quality: "waiting",
          mask: 0,
          severe: false,
        };
      }
      if (!info?.layer || info.index < 0) return;
      const key = info.layer.id;
      const tile = visible.find(
        (t) => key === "tile:" + t.key || key === "tile:" + t.key + "-points",
      );
      if (tile && info.index < tile.header.records)
        return { ...hit(tile, info.index), at: point };
    },
    [visible, failure],
  );

  useEffect(() => {
    const element = host.current;
    if (!element) return;
    function wheel(e: WheelEvent) {
      if (!element || drawing || failure) return;
      e.preventDefault();
      const rect = element.getBoundingClientRect();
      const point = project(camera, size).world([
        e.clientX - rect.left,
        e.clientY - rect.top,
      ]);
      const dy = e.deltaY * (e.deltaMode === 1 ? 14 : 1);
      change(
        zoomAt(
          camera,
          point,
          clamp(-dy * (e.ctrlKey ? 0.012 : 0.0023), -0.55, 0.55),
        ),
      );
      setPick(undefined);
    }
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [camera, size, change, drawing, failure]);

  function local(e: ReactPointerEvent): Point {
    const r = e.currentTarget.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  }
  function distance() {
    const [a, b] = pointers.current.values();
    return b ? Math.hypot(b[0] - a[0], b[1] - a[1]) : 0;
  }
  function down(e: ReactPointerEvent<HTMLDivElement>) {
    if (e.button !== 0 || failure || (e.target as Element).closest("button, a"))
      return;
    const p = local(e);
    e.currentTarget.setPointerCapture(e.pointerId);
    pointers.current.set(e.pointerId, p);
    drag.current = { start: p, last: p, camera, distance: distance() };
    setPick(undefined);
    if (drawing) setPolygon([p]);
  }
  function move(e: ReactPointerEvent<HTMLDivElement>) {
    if (failure) return;
    const p = local(e),
      d = drag.current;
    cancelAnimationFrame(renderFrame.current);
    if (!d) {
      if ((e.target as Element).closest("button, a")) {
        setPick(undefined);
        return;
      }
      renderFrame.current = requestAnimationFrame(() => {
        const found = pickAt(p);
        setPick(found && { ...found, snapshot: view.snapshot });
      });
      return;
    }
    pointers.current.set(e.pointerId, p);
    if (drawing) {
      if (Math.hypot(p[0] - d.last[0], p[1] - d.last[1]) > 4) {
        d.last = p;
        setPolygon((old) => [
          ...(old.length >= 127 ? old.filter((_, i) => i % 2 === 0) : old),
          p,
        ]);
      }
    } else if (pointers.current.size === 2 && d.distance) {
      const [a, b] = pointers.current.values();
      change(
        zoomAt(
          d.camera,
          project(d.camera, size).world([(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]),
          Math.log2(Math.max(1, distance()) / d.distance),
        ),
      );
    } else {
      const dx = p[0] - d.start[0],
        dy = p[1] - d.start[1];
      if (Math.abs(dx) + Math.abs(dy) < 3) return;
      change({
        ...d.camera,
        x: clamp(d.camera.x - dx / projection.xScale, 0, WORLD),
        y: clamp(d.camera.y - dy / projection.yScale, 0, WORLD),
      });
    }
  }
  function end(e: ReactPointerEvent<HTMLDivElement>) {
    const d = drag.current;
    pointers.current.delete(e.pointerId);
    if (!d) return;
    drag.current = null;
    if (e.type === "pointercancel") {
      setPolygon([]);
      return;
    }
    const p = local(e);
    if (drawing) {
      if (polygon.length >= 3)
        onSelect?.(polygon.map((p) => quantize(world(p))));
      setPolygon([]);
      setDrawing(false);
    } else if (
      !d.distance &&
      Math.hypot(p[0] - d.start[0], p[1] - d.start[1]) < 4
    ) {
      const chosen = pickAt(p);
      if (!chosen) return;
      if (chosen.aggregate)
        fly({ x: chosen.x, y: chosen.y, zoom: Math.min(camera.zoom + 2, 10) });
      else onNode(chosen.value);
    }
  }
  function zoom(delta: number) {
    fly(zoomAt(camera, [camera.x, camera.y], delta));
  }
  function cancelDrawing() {
    drag.current = null;
    pointers.current.clear();
    setPolygon([]);
    setDrawing(false);
  }
  function keysPressed(e: KeyboardEvent) {
    if (e.key === "Escape" && (drawing || outline)) {
      e.preventDefault();
      if (drawing) cancelDrawing();
      else onClearSelection?.();
      return;
    }
    if (e.currentTarget !== e.target) return;
    switch (e.key) {
      case "+":
      case "=":
        zoom(0.75);
        break;
      case "-":
        zoom(-0.75);
        break;
      case "Escape":
      case "0":
        cancelDrawing();
        fly(isolated?.camera ?? HOME);
        break;
      case "ArrowLeft":
      case "ArrowRight":
      case "ArrowUp":
      case "ArrowDown":
        change({
          ...camera,
          x: clamp(
            camera.x +
              ((e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0) *
                60) /
                projection.xScale,
            0,
            WORLD,
          ),
          y: clamp(
            camera.y +
              ((e.key === "ArrowDown" ? 1 : e.key === "ArrowUp" ? -1 : 0) *
                60) /
                projection.yScale,
            0,
            WORLD,
          ),
        });
        break;
      default:
        return;
    }
    e.preventDefault();
  }
  const familyZoom = (_: Metric, [x, y]: Point) => fly({ x, y, zoom: 1.38 });
  return (
    <div
      ref={host}
      className={
        "mn-map" + (drawing ? " is-drawing" : "") + (pick ? " is-picking" : "")
      }
      role="region"
      aria-label={(release ? release + " " : "") + "Issue map"}
      aria-describedby={help}
      tabIndex={0}
      onKeyDown={keysPressed}
      onPointerDown={down}
      onPointerUp={end}
      onPointerCancel={end}
      onPointerMove={move}
      onPointerLeave={() => {
        cancelAnimationFrame(renderFrame.current);
        setPick(undefined);
      }}
    >
      <span id={help} className="sr-only">
        Use arrow keys to pan, plus and minus to zoom, or 0 to fit. The table
        lists individual executions. Escape cancels drawing or clears the
        selection.
      </span>
      <MapLabels
        size={size}
        camera={camera}
        tiles={tiles}
        hover={hover}
        issues={issues}
        onIssue={onIssue}
        onFamily={familyZoom}
        showLabels={!drawing && !failure && showLabels}
      />
      <canvas
        ref={canvas}
        tabIndex={-1}
        inert
        aria-hidden="true"
        data-records={index.size}
        data-highlighted={hovered.length}
        data-density={bins}
        data-segments={lines.length}
        data-visible-segments={highlight.length || background.length}
      />
      {marker && !failure && !drawing && (
        <span
          key={sourceNode}
          className="mn-source-marker"
          aria-hidden="true"
          style={{ left: marker[0], top: marker[1] }}
        />
      )}
      {!failure && (
        <div className="mn-map-tools">
          <button
            title="Zoom in (+)"
            aria-label="Zoom in"
            onClick={() => zoom(0.75)}
          >
            <Plus size={15} />
          </button>
          <button
            title="Zoom out (−)"
            aria-label="Zoom out"
            onClick={() => zoom(-0.75)}
          >
            <Minus size={15} />
          </button>
          <button
            title="Fit population (0)"
            aria-label="Fit population"
            onClick={() => fly(isolated?.camera ?? HOME)}
          >
            <Focus size={15} />
          </button>
          {onSelect && (
            <button
              title="Draw a selection"
              aria-label="Lasso selection"
              aria-pressed={drawing}
              onClick={() => (drawing ? cancelDrawing() : setDrawing(true))}
            >
              <Lasso size={15} />
            </button>
          )}
          <button
            title="Toggle labels"
            aria-label="Show labels"
            aria-pressed={showLabels}
            onClick={() => setShowLabels((v) => !v)}
          >
            <Tags size={15} />
          </button>
        </div>
      )}
      {!failure && (
        <div className="mn-map-caption">
          <span>{release ?? "Grouped by issue"}</span>
          <span>
            {loading && !tiles.length
              ? "Loading map…"
              : bins
                ? "Density bins"
                : num(index.size) + " loaded"}{" "}
            · {(2 ** camera.zoom).toFixed(1)}×
            {hover &&
              hover !== view.issue &&
              tiles.some((t) => t.header.secondary_truncated) &&
              " · Partial highlight, isolate for all"}
          </span>
        </div>
      )}
      {!failure && links && (
        <div className="mn-links-status">
          {bins
            ? "Zoom in for session paths"
            : connections.isError
              ? "Session paths unavailable"
              : connections.isFetching
                ? "Loading paths…"
                : path.isError && focus
                  ? "Selected path unavailable"
                  : highlight.length
                    ? num(highlight.length) +
                      " highlighted · visible consecutive turns"
                    : num(background.length) +
                      " links shown" +
                      (background.length < lines.length ||
                      connections.data?.truncated
                        ? " · dense paths hidden · hover a trace"
                        : "")}
        </div>
      )}
      {!drawing && highlight.length > 0 && (
        <svg
          className="mn-turns"
          aria-hidden
          width={size.width}
          height={size.height}
        >
          {highlight.slice(0, 36).map((line, i) => {
            const a = pixel(line.a),
              b = pixel(line.b);
            return (
              <g key={line.edge[0]}>
                <path
                  d="M-4 -3 L2 0 L-4 3"
                  fill="none"
                  stroke="currentColor"
                  transform={`translate(${(a[0] + b[0]) / 2},${(a[1] + b[1]) / 2}) rotate(${(Math.atan2(b[1] - a[1], b[0] - a[0]) * 180) / Math.PI})`}
                />
                {i === 0 && (
                  <text x={a[0] + 7} y={a[1] - 6}>
                    {line.edge[2]}
                  </text>
                )}
                <text x={b[0] + 7} y={b[1] - 6}>
                  {line.edge[2] + 1}
                </text>
              </g>
            );
          })}
        </svg>
      )}
      {outline && !drawing && (
        <svg
          className="mn-turns mn-outline"
          width={size.width}
          height={size.height}
          aria-hidden
        >
          <polygon
            points={outline.map((p) => projection.pixel(p).join(",")).join(" ")}
            fill="currentColor"
            fillOpacity={0.035}
            stroke="currentColor"
            strokeOpacity={0.8}
            strokeDasharray="5 4"
          />
        </svg>
      )}
      {drawing && (
        <>
          <div className="mn-lasso-hint">
            Draw around nodes to select{" "}
            <button onClick={cancelDrawing} aria-label="Cancel selection">
              <X size={13} />
            </button>
          </div>
          <svg
            className="mn-turns"
            width={size.width}
            height={size.height}
            aria-hidden
          >
            <polygon
              points={polygon.map((p) => p.join(",")).join(" ")}
              fill="currentColor"
              fillOpacity={0.12}
              stroke="currentColor"
              strokeDasharray="4 3"
            />
          </svg>
        </>
      )}
      {failure ? (
        <div role="status" className="mn-map-block">
          <TriangleAlert size={22} />
          <strong>Interactive rendering is unavailable</strong>
          <p>Use the table to explore the same population and evidence.</p>
          <button className="mn-btn" onClick={onTable}>
            Open table
          </button>
        </div>
      ) : error ? (
        <div className="mn-map-block">
          <Failure error={error} retry={refresh} />
        </div>
      ) : loading && !tiles.length ? (
        <span className="sr-only" role="status">
          Loading map…
        </span>
      ) : (
        pick && <Tooltip pick={pick} size={size} issues={issues} />
      )}
    </div>
  );
}
